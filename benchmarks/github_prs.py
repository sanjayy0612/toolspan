"""Compare direct broker calls and sandboxed execution for a bounded GitHub PR scan."""

import argparse
import asyncio
import json
from itertools import permutations
from math import ceil
from pathlib import Path
from statistics import median
from time import perf_counter

from mcp.types import CallToolResult, ListToolsResult, TextContent, Tool

from toolspan.gateway import Gateway
from toolspan.server import connect_gateway
from toolspan.workflow import WorkflowRunner

LIST = "github/list_pull_requests"
CHECK = "github/pull_request_read"
FAILURES = ("failure", "timed_out", "action_required", "startup_failure")
SCRIPT = """
function unpack(reply) {
  if (!reply.ok) throw new Error("Upstream call failed");
  return JSON.parse(reply.result.content[0].text);
}
const list = unpack(invokeTool(listId, query));
const prs = (Array.isArray(list) ? list : list.pull_requests).slice(0, query.perPage);
const replies = invokeTools(prs.map((pr) => ({
  tool_id: checkId,
  arguments: { owner: query.owner, repo: query.repo, method: "get_check_runs",
               perPage: 30, pullNumber: pr.number },
})));
return prs.map((pr, index) => ({
  number: pr.number,
  failing_checks: unpack(replies[index]).check_runs
    .filter((check) => failures.includes(check.conclusion))
    .map((check) => check.name).sort(),
})).filter((pr) => pr.failing_checks.length);
"""


class Fixture:
    async def list_tools(self, cursor=None):
        return ListToolsResult(
            tools=[
                Tool(name=tool.split("/")[1], inputSchema={"type": "object"})
                for tool in (LIST, CHECK)
            ]
        )

    async def call_tool(self, name, args):
        await asyncio.sleep(0.03)
        if name == LIST.split("/")[1]:
            payload = [{"number": n, "body": "x" * 900} for n in range(1, args["perPage"] + 1)]
        else:
            payload = {
                "check_runs": [
                    {"name": "lint", "conclusion": "success"},
                    {
                        "name": "tests",
                        "conclusion": "failure" if args["pullNumber"] % 2 else "success",
                    },
                ]
            }
        return CallToolResult(content=[TextContent(type="text", text=json.dumps(payload))])


def unpack(reply: dict):
    if reply.get("isError"):
        raise RuntimeError("GitHub MCP rejected a benchmark call.")
    return json.loads(reply["content"][0]["text"])


async def direct(gateway: Gateway, query: dict):
    listing = await gateway.invoke_tool(LIST, query)
    items = unpack(listing)
    prs = (items if isinstance(items, list) else items["pull_requests"])[: query["perPage"]]
    if not prs:
        raise RuntimeError("The benchmark needs at least one open PR.")
    responses = await asyncio.gather(
        *(
            gateway.invoke_tool(
                CHECK,
                {
                    "owner": query["owner"],
                    "repo": query["repo"],
                    "method": "get_check_runs",
                    "perPage": 30,
                    "pullNumber": pr["number"],
                },
            )
            for pr in prs
        )
    )
    rows = [
        {
            "number": pr["number"],
            "failing_checks": sorted(
                check["name"]
                for check in unpack(response)["check_runs"]
                if check.get("conclusion") in FAILURES
            ),
        }
        for pr, response in zip(prs, responses, strict=True)
    ]
    incoming_bytes = sum(len(json.dumps(item).encode()) for item in [listing, *responses])
    return [row for row in rows if row["failing_checks"]], incoming_bytes, len(prs) + 1


def workflow_code(query: dict) -> str:
    return (
        f"const query = {json.dumps(query)}, listId = {json.dumps(LIST)}, "
        f"checkId = {json.dumps(CHECK)}, failures = {json.dumps(FAILURES)};\n" + SCRIPT
    )


async def compare(gateway: Gateway, args) -> None:
    query = {"owner": args.owner, "repo": args.repo, "state": "open", "perPage": args.prs}
    code = workflow_code(query)
    modes = ("direct", "cold_workflow", "warm_workflow")
    schedules = tuple(permutations(modes))
    # Across each six rounds, every mode leads, follows, and finishes twice.
    timings = {mode: [] for mode in modes}
    output_sizes = {mode: [] for mode in modes}
    counts = []
    differences = {"warm_minus_direct": [], "warm_minus_cold": []}

    async def workflow(runner):
        result = await runner.run(code, [LIST, CHECK])
        return result, len(json.dumps(result).encode()), None

    async with (
        WorkflowRunner(gateway, reuse_workers=False) as cold,
        WorkflowRunner(gateway, reuse_workers=True) as warm,
    ):
        await workflow(warm)
        operations = {
            "direct": lambda: direct(gateway, query),
            "cold_workflow": lambda: workflow(cold),
            "warm_workflow": lambda: workflow(warm),
        }
        for index in range(args.runs):
            results = {}
            elapsed = {}
            for mode in schedules[index % len(schedules)]:
                started = perf_counter()
                result, size, calls = await operations[mode]()
                elapsed[mode] = (perf_counter() - started) * 1000
                timings[mode].append(elapsed[mode])
                output_sizes[mode].append(size)
                results[mode] = result
                if calls is not None:
                    counts.append(calls)
            if not results["direct"] == results["cold_workflow"] == results["warm_workflow"]:
                raise RuntimeError("Direct, cold and warm workflow summaries differ.")
            differences["warm_minus_direct"].append(elapsed["warm_workflow"] - elapsed["direct"])
            differences["warm_minus_cold"].append(
                elapsed["warm_workflow"] - elapsed["cold_workflow"]
            )

    print(
        json.dumps(
            {
                "upstream": "github_mcp" if args.config else "fixture",
                "paired_runs": args.runs,
                "warmup_runs_excluded": 1,
                "upstream_calls_per_direct_run": counts,
                "p50_ms": {name: round(median(values), 2) for name, values in timings.items()},
                "p95_ms": {
                    name: round(sorted(values)[ceil(len(values) * 0.95) - 1], 2)
                    for name, values in timings.items()
                },
                "median_paired_difference_ms": {
                    name: round(median(values), 2) for name, values in differences.items()
                },
                "samples_ms": {
                    name: [round(value, 2) for value in values] for name, values in timings.items()
                },
                "median_result_bytes_to_host": {
                    name: median(values) for name, values in output_sizes.items()
                },
                "excludes": ["model generation", "model turns", "token usage", "MCP envelopes"],
            },
            indent=2,
        )
    )


async def run(args) -> None:
    if args.config:
        async with connect_gateway(args.config) as gateway:
            await compare(gateway, args)
    else:
        fixture = Fixture()
        gateway = Gateway(
            {"github": fixture}, {"github": frozenset({LIST.split("/")[1], CHECK.split("/")[1]})}
        )
        await gateway.discover()
        await compare(gateway, args)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--config", type=Path, help="Use a real GitHub MCP configuration")
    parser.add_argument("--owner", default="github")
    parser.add_argument("--repo", default="github-mcp-server")
    parser.add_argument("--prs", type=int, choices=range(1, 9), default=4)
    parser.add_argument("--runs", type=int, default=12)
    args = parser.parse_args()
    if args.runs < 1:
        parser.error("--runs must be positive")
    asyncio.run(run(args))

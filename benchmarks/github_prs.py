"""Compare direct broker calls and sandboxed execution for a bounded GitHub PR scan."""

import argparse
import asyncio
import json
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


async def compare(gateway: Gateway, args) -> None:
    query = {"owner": args.owner, "repo": args.repo, "state": "open", "perPage": args.prs}
    code = (
        f"const query = {json.dumps(query)}, listId = {json.dumps(LIST)}, "
        f"checkId = {json.dumps(CHECK)}, failures = {json.dumps(FAILURES)};\n" + SCRIPT
    )
    runner = WorkflowRunner(gateway)
    timings = {"direct": [], "workflow": []}
    output_sizes = {"direct": [], "workflow": []}
    counts = []

    async def workflow():
        result = await runner.run(code, [LIST, CHECK])
        return result, len(json.dumps(result).encode()), None

    for index in range(args.runs):
        results = {}
        modes = [("direct", lambda: direct(gateway, query)), ("workflow", workflow)]
        if index % 2:
            modes.reverse()
        for mode, operation in modes:
            started = perf_counter()
            result, size, calls = await operation()
            timings[mode].append(round((perf_counter() - started) * 1000, 2))
            output_sizes[mode].append(size)
            results[mode] = result
            if calls is not None:
                counts.append(calls)
        if results["direct"] != results["workflow"]:
            raise RuntimeError("Direct and workflow outputs differ.")

    print(
        json.dumps(
            {
                "upstream": "github_mcp" if args.config else "fixture",
                "paired_runs": args.runs,
                "upstream_calls_per_direct_run": counts,
                "median_ms": {name: median(values) for name, values in timings.items()},
                "samples_ms": timings,
                "median_result_bytes_to_host": {
                    name: median(values) for name, values in output_sizes.items()
                },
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
    parser.add_argument("--runs", type=int, default=10)
    args = parser.parse_args()
    if args.runs < 1:
        parser.error("--runs must be positive")
    asyncio.run(run(args))

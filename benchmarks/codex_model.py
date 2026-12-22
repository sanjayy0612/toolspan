"""Measure actual Codex model usage with two tool surfaces on one GitHub connection."""

import argparse
import asyncio
import json
from collections import Counter
from tempfile import TemporaryDirectory
from time import perf_counter

from benchmarks.codex_access import probe
from benchmarks.github_prs import CHECK, FAILURES, LIST, direct
from toolspan.embedded import HostConnection, open_executor
from toolspan.gateway import GatewayError

QUERY = {"owner": "github", "repo": "github-mcp-server", "state": "open", "perPage": 2}
LIST_NAME = LIST.split("/")[1]
CHECK_NAME = CHECK.split("/")[1]
TASK = (
    "For github/github-mcp-server, list the first two open PRs and inspect the first page "
    "of up to 30 CI check runs for each. Return a JSON object with a failures array containing only PRs that have failed "
    f"checks (conclusions: {', '.join(FAILURES)}). "
    'Each item has "number" and a sorted "failing_checks" array of check names. '
    "Use an empty failures array if neither PR has failing checks. Use the supplied tools to verify the result."
)
ANSWER_SCHEMA = {
    "type": "object",
    "properties": {
        "failures": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {
                    "number": {"type": "integer"},
                    "failing_checks": {"type": "array", "items": {"type": "string"}},
                },
                "required": ["number", "failing_checks"],
                "additionalProperties": False,
            },
        },
    },
    "required": ["failures"],
    "additionalProperties": False,
}


def tool(name, description, schema):
    return {"name": name, "description": description, "inputSchema": schema}


WORKFLOW = tool(
    "run_workflow",
    "Run a synchronous JavaScript function body with a top-level return. Do not wrap it in a function or use await. "
    "Use invokeTool(toolId, args) or invokeTools([{tool_id, arguments}]) for a parallel batch. "
    "Each reply is {ok, result}; parse reply.result.content[0].text for the upstream JSON. "
    "Available tool IDs are github/list_pull_requests and github/pull_request_read.",
    {
        "type": "object",
        "properties": {
            "code": {"type": "string"},
            "tool_ids": {"type": "array", "items": {"type": "string"}},
        },
        "required": ["code", "tool_ids"],
        "additionalProperties": False,
    },
)


async def experiment(connection, rpc, send, receive, *, model, pairs):
    calls = Counter()

    async def dispatch(name, arguments):
        if {k: arguments.get(k) for k in ("owner", "repo")} != {
            "owner": QUERY["owner"],
            "repo": QUERY["repo"],
        }:
            raise GatewayError("The benchmark only accesses its public fixture repository.")
        if name == LIST_NAME:
            # The benchmark fixes pagination and filters identically for both surfaces.
            arguments = QUERY
        if name == CHECK_NAME and (
            arguments.get("method") != "get_check_runs" or arguments.get("perPage") != 30
        ):
            raise GatewayError("Use the first page of up to 30 check runs.")
        if sum(calls.values()) >= 8:
            raise GatewayError("Benchmark upstream call budget exceeded.")
        calls[name] += 1
        return await connection.call_tool(name, arguments)

    allowed = frozenset({LIST_NAME, CHECK_NAME})
    async with open_executor(
        {"github": HostConnection(connection.list_tools, dispatch)}, {"github": allowed}
    ) as executor:
        expected, _, _ = await direct(executor.gateway, QUERY)
        schemas = [
            tool(
                name,
                executor.gateway.catalog[f"github/{name}"].description or "",
                executor.gateway.catalog[f"github/{name}"].inputSchema,
            )
            for name in sorted(allowed)
        ]
        for pair in range(pairs):
            for mode in ("direct", "workflow") if pair % 2 == 0 else ("workflow", "direct"):
                calls.clear()
                dynamic_tools = schemas if mode == "direct" else [WORKFLOW]
                started = perf_counter()
                thread = await rpc(
                    "thread/start",
                    {
                        "isolatedDynamicTools": True,
                        "ephemeral": True,
                        "environments": [],
                        "baseInstructions": "You are a read-only GitHub PR reporting assistant.",
                        "developerInstructions": "Use only supplied tools. Follow the output schema.",
                        "dynamicTools": dynamic_tools,
                        **({"model": model} if model else {}),
                    },
                )
                model = thread["model"]
                thread_id = thread["thread"]["id"]
                mode_hint = (
                    "Use individual tools with state=open, perPage=2 for listing and "
                    "method=get_check_runs, perPage=30 for checks."
                    if mode == "direct"
                    else "Use run_workflow with one synchronous JavaScript function body and a top-level return. Do not use async or await. Call "
                    "github/list_pull_requests with owner, repo, state=open and perPage=2. "
                    "The list can be an array or have a pull_requests array. Call "
                    "github/pull_request_read with owner, repo, pullNumber, "
                    "method=get_check_runs and perPage=30. Its JSON has a check_runs array."
                )
                await rpc(
                    "turn/start",
                    {
                        "threadId": thread_id,
                        "input": [{"type": "text", "text": TASK + "\n" + mode_hint}],
                        "outputSchema": ANSWER_SCHEMA,
                        "effort": "low",
                    },
                )
                usage = answer = status = None
                invocations = 0
                tool_errors = []
                while True:
                    event = await receive()
                    method, params = event.get("method"), event.get("params", {})
                    if method == "item/tool/call" and params.get("threadId") == thread_id:
                        invocations += 1
                        name, arguments = params["tool"], params["arguments"]
                        try:
                            if invocations > 8 or name not in {t["name"] for t in dynamic_tools}:
                                raise GatewayError("Unexpected tool invocation.")
                            if mode == "workflow":
                                result = await executor.run(
                                    arguments["code"], arguments["tool_ids"]
                                )
                            else:
                                response = await executor.gateway.invoke_tool(
                                    f"github/{name}", arguments
                                )
                                if response.get("isError"):
                                    raise GatewayError("The upstream tool rejected the call.")
                                result = json.loads(response["content"][0]["text"])
                            reply = {
                                "success": True,
                                "contentItems": [{"type": "inputText", "text": json.dumps(result)}],
                            }
                        except GatewayError as exc:
                            tool_errors.append(str(exc))
                            reply = {
                                "success": False,
                                "contentItems": [{"type": "inputText", "text": str(exc)}],
                            }
                        await send({"id": event["id"], "result": reply})
                    elif "id" in event and method:
                        raise RuntimeError(f"Unexpected App Server request: {method}")
                    if params.get("threadId") != thread_id:
                        continue
                    if method == "thread/tokenUsage/updated":
                        usage = params["tokenUsage"]["total"]
                    if method == "item/completed" and params["item"]["type"] == "agentMessage":
                        answer = params["item"]["text"]
                    if method == "turn/completed":
                        status = params["turn"]["status"]
                        break
                try:
                    correct = json.loads(answer)["failures"] == expected
                except (TypeError, KeyError, json.JSONDecodeError):
                    correct = False
                verified = correct and calls == Counter({LIST_NAME: 1, CHECK_NAME: 2})
                print(
                    json.dumps(
                        {
                            "pair": pair + 1,
                            "mode": mode,
                            "model": model,
                            "status": status,
                            "verified": verified,
                            "usage": usage,
                            "agent_tool_calls": invocations,
                            "tool_errors": tool_errors,
                            "upstream_calls": dict(calls),
                            "latency_s": round(perf_counter() - started, 2),
                        }
                    ),
                    flush=True,
                )
                if status != "completed" or not usage or not verified:
                    raise RuntimeError("Run failed correctness or token reporting; do not compare.")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--model")
    parser.add_argument("--pairs", type=int, choices=(1, 2, 3), default=1)
    args = parser.parse_args()

    async def compare(connection, rpc, send, receive):
        await experiment(connection, rpc, send, receive, model=args.model, pairs=args.pairs)

    with TemporaryDirectory(prefix="toolspan-model-") as logs:
        asyncio.run(probe(logs, github=True, experiment=compare))

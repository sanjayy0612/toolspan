"""Measure Codex model usage with upstream tools and with the shipped Toolspan server."""

import argparse
import asyncio
import json
from collections import Counter
from statistics import median
from tempfile import TemporaryDirectory
from time import perf_counter

from benchmarks.codex_access import probe
from benchmarks.github_prs import FAILURES, direct
from benchmarks.pinned_prs import QUERY, PinnedUpstream
from benchmarks.surface import ALLOWED, definitions, open_toolspan, texts
from toolspan.gateway import Gateway, GatewayError

ARMS = ("direct", "toolspan")
EFFORT = "low"
MAX_AGENT_CALLS = 24
MAX_UPSTREAM_CALLS = 40
TOKENS = {
    "input_tokens": "inputTokens",
    "cached_input_tokens": "cachedInputTokens",
    "output_tokens": "outputTokens",
    "total_tokens": "totalTokens",
}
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


def task_prompt(query: dict) -> str:
    return (
        f"Which of the {query['perPage']} most recently created open pull requests in "
        f"{query['owner']}/{query['repo']} have failing CI checks? Consider the first 30 check "
        f"runs of each. A check fails when its conclusion is one of: {', '.join(FAILURES)}. "
        "Answer with a JSON object whose failures array has one item per pull request that has "
        'failing checks. Each item has "number" and "failing_checks", the sorted check names.'
    )


def schedule(pairs: int) -> list[tuple[int, str]]:
    return [
        (pair, arm) for pair in range(1, pairs + 1) for arm in (ARMS if pair % 2 else ARMS[::-1])
    ]


def require_failures(expected: list) -> None:
    if not expected:
        raise ValueError(
            "The expected answer is empty, so a run that checks nothing would pass. "
            "Use the pinned fixture, or a repository or --prs value with failing checks."
        )


def score(answer: str | None, expected: list) -> bool:
    try:
        rows = [
            (row["number"], sorted(row["failing_checks"])) for row in json.loads(answer)["failures"]
        ]
        return sorted(rows) == sorted((row["number"], row["failing_checks"]) for row in expected)
    except (TypeError, KeyError, ValueError):
        return False


def medians(rows: list[dict]) -> dict:
    used = [row["usage"] for row in rows if row["usage"]]
    return {
        "runs": len(rows),
        "runs_with_usage": len(used),
        **{
            name: median(usage[key] for usage in used) if used else None
            for name, key in TOKENS.items()
        },
        "latency_s": median(row["latency_s"] for row in rows) if rows else None,
    }


def summarize(rows: list[dict]) -> dict:
    summary = {}
    for arm in ARMS:
        runs = [row for row in rows if row["mode"] == arm]
        passed = [row for row in runs if row["success"]]
        summary[arm] = {
            "runs": len(runs),
            "successes": len(passed),
            "success_rate": len(passed) / len(runs) if runs else None,
            "rejected_calls": sum(len(row["rejected_calls"]) for row in runs),
            "median_all_runs": medians(runs),
            "median_successful_runs": medians(passed),
        }
    return summary


class RecordedUpstream:
    """Apply one policy to both arms and count the calls that reach the connection."""

    def __init__(self, connection, query: dict) -> None:
        self.connection = connection
        self.repository = {key: query[key] for key in ("owner", "repo")}
        self.calls = Counter()
        self.rejections = 0

    async def list_tools(self, cursor=None):
        return await self.connection.list_tools(cursor)

    def reset(self) -> None:
        self.calls.clear()
        self.rejections = 0

    async def call_tool(self, name: str, arguments: dict):
        try:
            if name not in ALLOWED:
                raise GatewayError("Unknown tool.")
            if {key: arguments.get(key) for key in self.repository} != self.repository:
                raise GatewayError("Only the repository named in the task is available.")
            if self.calls.total() >= MAX_UPSTREAM_CALLS:
                raise GatewayError("The upstream call budget is exhausted.")
            self.calls[name] += 1
            result = await self.connection.call_tool(name, arguments)
        except Exception:
            self.rejections += 1
            raise
        self.rejections += bool(result.isError)
        return result


async def run_trial(rpc, send, receive, *, surface, tools, prompt, expected, model, timeout):
    """Run one model turn. Every outcome becomes a row, including crashes and timeouts."""
    row = {
        "model": model,
        "status": None,
        "success": False,
        "error": None,
        "usage": None,
        "agent_tool_calls": 0,
        "rejected_calls": [],
        "answer": None,
    }
    thread_id = turn_id = None
    pending = set()

    async def answer_call(event):
        name = event["params"]["tool"]
        row["agent_tool_calls"] += 1
        try:
            if row["agent_tool_calls"] > MAX_AGENT_CALLS:
                raise GatewayError("The tool call budget is exhausted.")
            if name not in {tool["name"] for tool in tools}:
                raise GatewayError("Unknown tool.")
            result = await surface.call_tool(name, event["params"]["arguments"])
            success = not result.isError
            content = texts(result) or [json.dumps(result.structuredContent)]
        except Exception as exc:  # noqa: BLE001
            # Report the failure to the model as a host would, and keep the run in the results.
            success = False
            known = isinstance(exc, GatewayError)
            content = [str(exc) if known else f"The tool call failed: {type(exc).__name__}."]
        if not success:
            row["rejected_calls"].append({"tool": name, "error": "\n".join(content)[:500]})
        items = [{"type": "inputText", "text": text} for text in content]
        await send({"id": event["id"], "result": {"success": success, "contentItems": items}})

    started = perf_counter()
    try:
        async with asyncio.timeout(timeout):
            thread = await rpc(
                "thread/start",
                {
                    "isolatedDynamicTools": True,
                    "ephemeral": True,
                    "environments": [],
                    "baseInstructions": "You are a read-only GitHub PR reporting assistant.",
                    "developerInstructions": "Use only supplied tools. Follow the output schema.",
                    "dynamicTools": tools,
                    **({"model": model} if model else {}),
                },
            )
            row["model"] = thread["model"]
            thread_id = thread["thread"]["id"]
            turn = await rpc(
                "turn/start",
                {
                    "threadId": thread_id,
                    "input": [{"type": "text", "text": prompt}],
                    "outputSchema": ANSWER_SCHEMA,
                    "effort": EFFORT,
                },
            )
            turn_id = turn["turn"]["id"]
            while row["status"] is None:
                event = await receive()
                method, params = event.get("method"), event.get("params", {})
                ours = params.get("threadId") == thread_id
                if ours and method == "item/tool/call":
                    # Calls that the model issues together must also run together.
                    task = asyncio.create_task(answer_call(event))
                    pending.add(task)
                    task.add_done_callback(pending.discard)
                elif "id" in event and method:
                    message = "The benchmark does not support this request."
                    await send({"id": event["id"], "error": {"code": -32601, "message": message}})
                    if ours:
                        row["rejected_calls"].append({"tool": method, "error": message})
                elif ours and method == "thread/tokenUsage/updated":
                    row["usage"] = params["tokenUsage"]["total"]
                elif (
                    ours and method == "item/completed" and params["item"]["type"] == "agentMessage"
                ):
                    row["answer"] = params["item"]["text"]
                elif ours and method == "turn/completed":
                    row["status"] = params["turn"]["status"]
                    row["error"] = (params["turn"].get("error") or {}).get("message")
    except TimeoutError:
        row["error"] = f"The run exceeded its {timeout} second deadline."
    except Exception as exc:  # noqa: BLE001
        row["error"] = f"{type(exc).__name__}: {exc}"
    row["latency_s"] = round(perf_counter() - started, 2)
    for task in pending:
        task.cancel()
    await asyncio.gather(*pending, return_exceptions=True)
    if turn_id and row["status"] is None:
        try:
            async with asyncio.timeout(10):
                await rpc("turn/interrupt", {"threadId": thread_id, "turnId": turn_id})
        except Exception as exc:  # noqa: BLE001
            row["error"] += f" Interrupting it failed: {type(exc).__name__}."
    row["success"] = row["status"] == "completed" and score(row["answer"], expected)
    return row


async def experiment(connection, rpc, send, receive, *, query, model, pairs, timeout):
    upstream = RecordedUpstream(connection, query)
    gateway = Gateway({"github": upstream}, {"github": ALLOWED})
    await gateway.discover()
    expected, _, _ = await direct(gateway, query)
    require_failures(expected)
    rows = []
    async with open_toolspan(upstream) as toolspan:
        surfaces = {
            "direct": (upstream, definitions(tool for _, tool in sorted(gateway.catalog.items()))),
            "toolspan": (toolspan, definitions((await toolspan.list_tools()).tools)),
        }
        for pair, mode in schedule(pairs):
            surface, tools = surfaces[mode]
            upstream.reset()
            result = await run_trial(
                rpc,
                send,
                receive,
                surface=surface,
                tools=tools,
                prompt=task_prompt(query),
                expected=expected,
                model=model,
                timeout=timeout,
            )
            # Later runs reuse the model that the first thread resolved.
            model = result["model"]
            row = {
                "pair": pair,
                "mode": mode,
                **result,
                "upstream_calls": dict(upstream.calls),
                "upstream_rejections": upstream.rejections,
            }
            rows.append(row)
            print(json.dumps(row), flush=True)
    return rows, summarize(rows)


def positive(value: str) -> int:
    number = int(value)
    if number < 1:
        raise argparse.ArgumentTypeError("must be positive")
    return number


def parse_args(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--model")
    parser.add_argument("--pairs", type=positive, default=2, help="Use an even number to balance")
    parser.add_argument("--timeout", type=positive, default=300, help="Seconds allowed per run")
    parser.add_argument("--live", action="store_true", help="Use GitHub instead of the fixture")
    parser.add_argument("--repo", default="github/github-mcp-server", help="Public, live runs only")
    parser.add_argument("--prs", type=int, choices=range(1, 9), default=2, help="Live runs only")
    return parser.parse_args(argv)


async def main(args, log_dir: str) -> None:
    query = QUERY
    if args.live:
        owner, repo = args.repo.split("/")
        query = {**QUERY, "owner": owner, "repo": repo, "perPage": args.prs}

    async def compare(connection, rpc, send, receive):
        _, summary = await experiment(
            connection if args.live else PinnedUpstream(),
            rpc,
            send,
            receive,
            query=query,
            model=args.model,
            pairs=args.pairs,
            timeout=args.timeout,
        )
        setup = {"upstream": "github_mcp" if args.live else "fixture", "effort": EFFORT}
        print(json.dumps({**setup, "pairs": args.pairs, "summary": summary}, indent=2))

    # Each run may also spend up to ten seconds being interrupted.
    limit = 60 + 2 * args.pairs * (args.timeout + 10)
    await probe(log_dir, github=args.live, experiment=compare, timeout=limit)


if __name__ == "__main__":
    with TemporaryDirectory(prefix="toolspan-model-") as logs:
        asyncio.run(main(parse_args(), logs))

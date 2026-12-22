"""Replay equivalent agent turns using real Toolspan calls and a local tokenizer."""

import argparse
import asyncio
import json
from pathlib import Path

import tiktoken

from benchmarks.github_prs import CHECK, LIST, direct, unpack, workflow_code
from benchmarks.pinned_prs import OWNER, REPO, PinnedUpstream
from benchmarks.surface import ALLOWED, definitions, open_toolspan, texts
from toolspan.embedded import HostConnection
from toolspan.gateway import Gateway
from toolspan.server import connect_gateway


class Transcript:
    def __init__(self, encoder, task: str, tools: list[dict]) -> None:
        self.encoder = encoder
        self.tools = tools
        self.messages = [{"role": "user", "content": task}]
        self.input_tokens = self.output_tokens = self.turns = 0

    def count(self, obj) -> int:
        wire = json.dumps(obj, ensure_ascii=False, separators=(",", ":"))
        return len(self.encoder.encode_ordinary(wire))

    def turn(self, output, results=None) -> None:
        self.turns += 1
        self.input_tokens += self.count({"tools": self.tools, "messages": self.messages})
        self.output_tokens += self.count(output)
        self.messages.append({"role": "assistant", "content": output})
        if results is not None:
            self.messages.extend({"role": "tool", "content": row} for row in results)

    def metrics(self) -> dict:
        return {
            "turns": self.turns,
            "input": self.input_tokens,
            "output": self.output_tokens,
            "total": self.input_tokens + self.output_tokens,
        }


def request(name: str, arguments: dict) -> dict:
    return {"name": name, "arguments": arguments}


async def compare(session, args, encoder) -> dict:
    observed = []

    async def list_page(cursor):
        return await session.list_tools(cursor=cursor)

    async def dispatch(name, arguments):
        result = await session.call_tool(name, arguments)
        observed.append((name, arguments, texts(result)))
        return result

    results = {}
    connection = HostConnection(list_page, dispatch)
    gateway = Gateway({"github": connection}, {"github": ALLOWED})
    await gateway.discover()
    async with open_toolspan(connection) as toolspan:

        async def serve(name, arguments):
            result = await toolspan.call_tool(name, arguments)
            if result.isError:
                raise RuntimeError(f"{name} failed: {texts(result)}")
            return texts(result)

        shipped = definitions((await toolspan.list_tools()).tools)
        query = {"owner": args.owner, "repo": args.repo, "state": "open", "perPage": args.prs}
        for task in ("single_lookup", "pr_scan"):
            observed.clear()
            if task == "single_lookup":
                pulls = unpack(await gateway.invoke_tool(LIST, query))
                pr = (pulls if isinstance(pulls, list) else pulls["pull_requests"])[0]
                observed.clear()
                check_args = {
                    "owner": args.owner,
                    "repo": args.repo,
                    "method": "get_check_runs",
                    "pullNumber": pr["number"],
                    "perPage": 30,
                }
                answer = unpack(await gateway.invoke_tool(CHECK, check_args))
                code = (
                    f"const reply = invokeTool({json.dumps(CHECK)}, {json.dumps(check_args)});\n"
                    "if (!reply.ok) throw new Error(reply.error);\n"
                    "return JSON.parse(reply.result.content[0].text);"
                )
                question = (
                    f"Return CI check runs for PR #{pr['number']} in {args.owner}/{args.repo}."
                )
                tool_ids = [CHECK]
                batches = [observed.copy()]
            else:
                answer, _, _ = await direct(gateway, query)
                code = workflow_code(query)
                question = (
                    f"Find failing checks for {args.prs} open PRs in {args.owner}/{args.repo}."
                )
                tool_ids = [LIST, CHECK]
                batches = [observed[:1], observed[1:]]
            direct_calls = len(observed)
            observed.clear()
            run_args = {"code": code, "tool_ids": tool_ids}
            reply = await serve("run_workflow", run_args)
            if json.loads(reply[0])["result"] != answer or len(observed) != direct_calls:
                raise RuntimeError(f"{task} did not produce equivalent results or call counts.")

            search_query = "pull request"
            discovered = await serve("find_tools", {"query": search_query})
            for mode in ("native_direct", "discovered_direct", "workflow"):
                if mode == "native_direct":
                    tools = definitions(tool for _, tool in sorted(gateway.catalog.items()))
                else:
                    # The server always registers all three tools.
                    tools = shipped
                replay = Transcript(encoder, question, tools)
                if mode != "native_direct":
                    replay.turn([request("find_tools", {"query": search_query})], [discovered])
                if mode == "workflow":
                    replay.turn(
                        [request("run_workflow", run_args)],
                        [reply],
                    )
                else:
                    for batch in batches:
                        if mode == "native_direct":
                            calls = [request(name, payload) for name, payload, _ in batch]
                            replies = [reply_texts for _, _, reply_texts in batch]
                        else:
                            calls = [
                                request(
                                    "invoke_tool",
                                    {"tool_id": f"github/{name}", "arguments": payload},
                                )
                                for name, payload, _ in batch
                            ]
                            replies = [await serve("invoke_tool", c["arguments"]) for c in calls]
                        replay.turn(calls, replies)
                replay.turn(answer)
                results.setdefault(task, {"upstream_calls_each": direct_calls})
                results[task][mode] = replay.metrics()
    return results


async def run(args) -> None:
    encoder = tiktoken.get_encoding("o200k_base")
    if args.config:
        async with connect_gateway(args.config) as host:
            results = await compare(host.sessions["github"], args, encoder)
    else:
        results = await compare(PinnedUpstream(), args, encoder)
    print(
        json.dumps(
            {
                "upstream": "github_mcp" if args.config else "fixture",
                "measurement": "scripted transcript replay, o200k_base; no model API calls",
                "tasks": results,
            },
            indent=2,
        )
    )


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--config", type=Path, help="Host-owned GitHub MCP configuration")
    parser.add_argument("--owner", default="github", help="Only applies with --config")
    parser.add_argument("--repo", default="github-mcp-server", help="Only applies with --config")
    parser.add_argument("--prs", type=int, choices=range(1, 9), default=4)
    args = parser.parse_args()
    if not args.config:
        args.owner, args.repo = OWNER, REPO
    asyncio.run(run(args))

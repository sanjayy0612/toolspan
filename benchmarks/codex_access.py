"""Probe Toolspan's access to a Codex thread's MCP dispatcher without a model turn."""

import argparse
import asyncio
import json
import os
import sys
from tempfile import TemporaryDirectory

from mcp.server.fastmcp import FastMCP
from mcp.types import CallToolResult, ListToolsResult

from toolspan.embedded import HostConnection, open_executor


def serve_fixture() -> None:
    server = FastMCP("Toolspan access fixture")

    @server.tool()
    def read_pr(number: int) -> dict:
        return {"number": number, "status": "passing"}

    server.run()


async def probe(
    log_dir: str,
    *,
    github: bool = False,
    experiment=None,
    timeout: float = 45,
    code_mode: bool = False,
) -> None:
    launch = json.dumps(sys.executable)
    registration = (
        f"mcp_servers={{toolspan_fixture={{command={launch},"
        'args=["-m","benchmarks.codex_access","--serve-fixture"]}}'
    )
    server_name = "toolspan_fixture"
    tool_name = "read_pr"
    code = (
        'const reply = invokeTool("fixture/read_pr", {number: 42});'
        "if (!reply.ok) throw new Error(reply.error);"
        "return JSON.parse(reply.result.content[0].text);"
    )
    env = dict(os.environ)
    if github:
        server_name = "toolspan_github"
        tool_name = "list_pull_requests"
        token = os.environ.pop("TOOLSPAN_GITHUB_TOKEN", "")
        if not token:
            raise RuntimeError("Set TOOLSPAN_GITHUB_TOKEN for the GitHub access probe.")
        env["TOOLSPAN_GITHUB_TOKEN"] = token
        registration = (
            'mcp_servers={toolspan_github={url="https://api.githubcopilot.com/mcp/",'
            'bearer_token_env_var="TOOLSPAN_GITHUB_TOKEN",'
            'http_headers={"X-MCP-Readonly"="true","X-MCP-Toolsets"="pull_requests"}}}'
        )
        code = (
            'const reply = invokeTool("fixture/list_pull_requests", '
            '{owner:"github", repo:"github-mcp-server", state:"open", perPage:1});'
            "if (!reply.ok) throw new Error(reply.error);"
            "const value = JSON.parse(reply.result.content[0].text);"
            "return (Array.isArray(value) ? value : value.pull_requests)[0].number;"
        )
    process = await asyncio.create_subprocess_exec(
        "codex",
        "app-server",
        *(("--enable", "code_mode", "--enable", "code_mode_only") if code_mode else ()),
        "--log-dir",
        log_dir,
        "-c",
        registration,
        env=env,
        stdin=asyncio.subprocess.PIPE,
        stdout=asyncio.subprocess.PIPE,
    )
    sequence = 0
    pending = {}
    events = asyncio.Queue()

    async def send(message):
        process.stdin.write(json.dumps(message).encode() + b"\n")
        await process.stdin.drain()

    async def drain_events():
        try:
            while line := await process.stdout.readline():
                event = json.loads(line)
                future = pending.get(event.get("id")) if "method" not in event else None
                if future is not None and not future.done():
                    future.set_result(event)
                else:
                    events.put_nowait(event)
        finally:
            events.put_nowait(None)
            for future in pending.values():
                if not future.done():
                    future.set_result(None)

    async def receive():
        event = await events.get()
        if event is None:
            raise RuntimeError("Codex App Server closed its event stream.")
        return event

    async def rpc(method, params):
        nonlocal sequence
        if reader.done():
            raise RuntimeError("Codex App Server has exited.")
        sequence += 1
        request_id = sequence
        future = asyncio.get_running_loop().create_future()
        pending[request_id] = future
        try:
            await send({"method": method, "id": request_id, "params": params})
            event = await future
        finally:
            pending.pop(request_id, None)
        if event is None:
            raise RuntimeError(f"Codex App Server exited during {method}.")
        if "error" in event:
            raise RuntimeError(f"{method}: {event['error'].get('message', 'RPC failed')}")
        return event["result"]

    reader = asyncio.create_task(drain_events())
    try:
        async with asyncio.timeout(timeout):
            await rpc(
                "initialize",
                {
                    "clientInfo": {"name": "toolspan_access", "version": "0.1.0"},
                    "capabilities": {"experimentalApi": True},
                },
            )
            await send({"method": "initialized"})
            thread = await rpc("thread/start", {"ephemeral": True})
            thread_id = thread["thread"]["id"]

            async def list_page(cursor):
                result = await rpc(
                    "mcpServerStatus/list",
                    {
                        "threadId": thread_id,
                        "serverName": server_name,
                        "detail": "toolsAndAuthOnly",
                        "cursor": cursor,
                    },
                )
                return ListToolsResult.model_validate(
                    {
                        "tools": [
                            tool
                            for entry in result["data"]
                            if entry["name"] == server_name
                            for tool in entry["tools"].values()
                        ],
                        "nextCursor": result.get("nextCursor"),
                    }
                )

            async def dispatch(name, arguments):
                response = await rpc(
                    "mcpServer/tool/call",
                    {
                        "threadId": thread_id,
                        "server": server_name,
                        "tool": name,
                        "arguments": arguments,
                    },
                )
                return CallToolResult.model_validate(response)

            if experiment is not None:
                await experiment(HostConnection(list_page, dispatch), rpc, send, receive)
                return

            async with open_executor(
                {"fixture": HostConnection(list_page, dispatch)},
                {"fixture": frozenset({tool_name})},
            ) as runner:
                result = await runner.run(code, [f"fixture/{tool_name}"])
                expected = (
                    isinstance(result, int) and result > 0
                    if github
                    else result == {"number": 42, "status": "passing"}
                )
                if not expected:
                    raise RuntimeError("Unexpected upstream response.")
                print(json.dumps({"dispatcher": "codex_app_server", "result": result}))
    finally:
        if process.returncode is None:
            process.terminate()
        await process.wait()
        await reader


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--serve-fixture", action="store_true", help=argparse.SUPPRESS)
    parser.add_argument("--github", action="store_true", help="Probe the official GitHub MCP")
    args = parser.parse_args()
    if args.serve_fixture:
        serve_fixture()
    else:
        with TemporaryDirectory(prefix="toolspan-codex-") as logs:
            asyncio.run(probe(logs, github=args.github))

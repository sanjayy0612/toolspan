import asyncio
import sys

from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client


def test_stdio_server_registers_and_invokes_tools(tmp_path):
    config = tmp_path / "toolspan.toml"
    config.write_text("[connectors]\n")

    async def scenario():
        params = StdioServerParameters(
            command=sys.executable,
            args=["-c", "from toolspan.server import main; main()", "--config", str(config)],
        )
        async with (
            asyncio.timeout(10),
            stdio_client(params) as (read, write),
            ClientSession(read, write) as session,
        ):
            await session.initialize()
            catalog = await session.list_tools()
            assert {tool.name for tool in catalog.tools} == {
                "find_tools",
                "invoke_tool",
                "run_workflow",
            }
            search = await session.call_tool("find_tools", {"query": "pull requests"})
            assert not search.isError
            denied = await session.call_tool(
                "invoke_tool", {"tool_id": "github/merge_pull_request", "arguments": {}}
            )
            assert denied.isError

    asyncio.run(scenario())

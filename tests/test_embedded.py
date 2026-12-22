import asyncio
import json

import pytest
from mcp.server.fastmcp import FastMCP
from mcp.shared.memory import create_connected_server_and_client_session

from toolspan.embedded import HostConnection, open_executor
from toolspan.gateway import GatewayError


def test_embedded_executor_borrows_host_dispatch_and_leaves_session_open(monkeypatch):
    monkeypatch.delenv("TOOLSPAN_GITHUB_TOKEN", raising=False)

    async def scenario():
        upstream = FastMCP("Fixture")
        dispatched = []

        @upstream.tool()
        def read_pr(number: int) -> dict:
            return {"number": number}

        async with create_connected_server_and_client_session(upstream) as session:

            async def list_page(cursor):
                return await session.list_tools(cursor=cursor)

            async def dispatch(name, args):
                dispatched.append((name, args))
                if args["number"] == 9:
                    raise GatewayError("Host policy denied this PR.")
                return await session.call_tool(name, args)

            connection = HostConnection(list_page, dispatch)
            async with open_executor(
                {"github": connection}, {"github": frozenset({"read_pr"})}
            ) as runner:
                assert runner.gateway.find_tools("read pr")[0]["id"] == "github/read_pr"
                assert await runner.run(
                    'return JSON.parse(invokeTool("github/read_pr", {number: 7}).result.content[0].text);',
                    ["github/read_pr"],
                ) == {"number": 7}
                assert (
                    await runner.run(
                        'return invokeTool("github/read_pr", {number: 9}).ok;', ["github/read_pr"]
                    )
                    is False
                )
                with pytest.raises(GatewayError, match="available tool IDs"):
                    await runner.run("return 1;", ["github/write_pr"])
            assert dispatched == [("read_pr", {"number": 7}), ("read_pr", {"number": 9})]
            response = await session.call_tool("read_pr", {"number": 8})
            assert json.loads(response.content[0].text) == {"number": 8}

    asyncio.run(scenario())


def test_embedded_requires_an_explicit_allowlist():
    async def scenario():
        with pytest.raises(ValueError, match="explicit read-tool allowlist"):
            async with open_executor({"github": object()}, {}):
                pytest.fail("A connection without policy must be rejected.")

    asyncio.run(scenario())

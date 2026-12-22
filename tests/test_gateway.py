import asyncio

import pytest
from mcp.types import CallToolResult, ListToolsResult, TextContent, Tool

from toolspan.gateway import Gateway, GatewayError

LIST_PULLS = Tool(
    name="list_pull_requests",
    description="Find open pull requests.",
    inputSchema={
        "type": "object",
        "properties": {"owner": {"type": "string"}},
        "required": ["owner"],
        "additionalProperties": False,
    },
)
WRITE_TOOL = Tool(name="merge_pull_request", inputSchema={"type": "object"})


class FixtureSession:
    def __init__(self):
        self.calls = []
        self.pages = []
        self.response = "ok"

    async def list_tools(self, cursor=None):
        self.pages.append(cursor)
        if cursor is None:
            return ListToolsResult(tools=[WRITE_TOOL], nextCursor="next")
        return ListToolsResult(tools=[LIST_PULLS])

    async def call_tool(self, name, arguments):
        self.calls.append((name, arguments))
        return CallToolResult(content=[TextContent(type="text", text=self.response)])


def test_discover_search_and_call():
    async def scenario():
        upstream = FixtureSession()
        gateway = Gateway({"github": upstream}, {"github": frozenset({LIST_PULLS.name})})
        await gateway.discover()
        assert upstream.pages == [None, "next"]
        assert [match["id"] for match in gateway.find_tools("open pull requests")] == [
            "github/list_pull_requests"
        ]
        assert gateway.find_tools("merge") == []
        with pytest.raises(GatewayError, match="allowlist"):
            await gateway.invoke_tool("github/merge_pull_request", {})
        with pytest.raises(GatewayError, match="input schema"):
            await gateway.invoke_tool("github/list_pull_requests", {"owner": 42})
        result = await gateway.invoke_tool("github/list_pull_requests", {"owner": "octocat"})
        assert result["content"][0]["text"] == "ok"
        assert upstream.calls == [("list_pull_requests", {"owner": "octocat"})]

    asyncio.run(scenario())


def test_oversize_result_is_rejected():
    async def scenario():
        upstream = FixtureSession()
        upstream.response = "x" * 65536
        gateway = Gateway({"github": upstream}, {"github": frozenset({LIST_PULLS.name})})
        await gateway.discover()
        with pytest.raises(GatewayError, match="size limit"):
            await gateway.invoke_tool("github/list_pull_requests", {"owner": "octocat"})

    asyncio.run(scenario())

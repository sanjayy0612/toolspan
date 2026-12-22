import asyncio

import httpx
import pytest
from mcp.types import ListToolsResult, Tool

from toolspan.gateway import Gateway, GatewayError


class RecordingUpstream:
    def __init__(self, schema):
        self.tool = Tool(name="read", inputSchema=schema)
        self.dispatched = []

    async def list_tools(self, cursor=None):
        return ListToolsResult(tools=[self.tool])

    async def call_tool(self, name, arguments):
        self.dispatched.append((name, arguments))
        raise httpx.ConnectError("private-upstream-endpoint")


def test_external_schema_reference_is_rejected_before_dispatch():
    async def scenario():
        upstream = RecordingUpstream(
            {"$ref": "https://schema.invalid/private.json", "type": "object"}
        )
        gateway = Gateway({"fixture": upstream}, {"fixture": frozenset({"read"})})
        await gateway.discover()

        with pytest.raises(GatewayError, match="schema could not be resolved"):
            await gateway.invoke_tool("fixture/read", {})
        assert upstream.dispatched == []

    asyncio.run(scenario())


def test_transport_details_are_not_returned_to_the_host():
    async def scenario():
        upstream = RecordingUpstream({"type": "object"})
        gateway = Gateway({"fixture": upstream}, {"fixture": frozenset({"read"})})
        await gateway.discover()

        with pytest.raises(GatewayError, match=r"^The upstream call failed\.$"):
            await gateway.invoke_tool("fixture/read", {})
        assert upstream.dispatched == [("read", {})]

    asyncio.run(scenario())

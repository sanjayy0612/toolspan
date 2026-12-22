import asyncio

import pytest
from mcp.types import CallToolResult, ListToolsResult, TextContent, Tool

from toolspan.gateway import Gateway, GatewayError
from toolspan.workflow import WorkflowRunner

TOOL = "github/read_pr"


class GitHubFixture:
    async def list_tools(self, cursor=None):
        return ListToolsResult(tools=[Tool(name="read_pr", inputSchema={"type": "object"})])

    async def call_tool(self, name, arguments):
        return CallToolResult(content=[TextContent(type="text", text=str(arguments["number"]))])


async def runner(timeout=20):
    gateway = Gateway({"github": GitHubFixture()}, {"github": frozenset({"read_pr"})})
    await gateway.discover()
    return WorkflowRunner(gateway, timeout=timeout)


def test_workflow_calls_upstream_and_reduces_results():
    async def scenario():
        workflow = await runner()
        result = await workflow.run(
            """
            const calls = [2, 3].map((number) => ({
              tool_id: "github/read_pr", arguments: {number},
            }));
            const results = invokeTools(calls);
            return {
              values: results.map(row => row.result.content[0].text),
              globals: [typeof process, typeof require, typeof fetch],
            };
            """,
            [TOOL],
        )
        assert result == {"values": ["2", "3"], "globals": ["undefined"] * 3}

    asyncio.run(scenario())


def test_workflow_rejects_unscoped_calls_and_excessive_batches():
    async def scenario():
        workflow = await runner()
        with pytest.raises(GatewayError, match="outside its scope"):
            await workflow.run('return invokeTool("github/write_pr", {});', [TOOL])
        with pytest.raises(GatewayError, match="call budget"):
            await workflow.run(
                'return invokeTools(Array(17).fill({tool_id: "github/read_pr", arguments: {}}));',
                [TOOL],
            )

    asyncio.run(scenario())


def test_workflow_enforces_deadline_and_can_run_again():
    async def scenario():
        workflow = await runner(timeout=1)
        with pytest.raises(GatewayError, match="deadline"):
            await workflow.run("while (true) {}", [TOOL])
        assert await workflow.run("return 42;", [TOOL]) == 42

    asyncio.run(scenario())

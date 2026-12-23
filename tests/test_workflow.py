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


def test_warm_worker_starts_fresh_context_rotates_and_closes():
    async def scenario():
        gateway = (await runner()).gateway
        async with WorkflowRunner(gateway, max_runs_per_worker=2) as workflow:
            assert await workflow.run("globalThis.marker = 42; return marker;", [TOOL]) == 42
            first = workflow._idle[0]
            assert first.completed_runs == 1
            assert await workflow.run("return typeof marker;", [TOOL]) == "undefined"
            assert first.completed_runs == 2
            assert first.process.returncode is not None
            assert await workflow.run("return 7;", [TOOL]) == 7
            replacement = workflow._idle[0]
            assert replacement.process.pid != first.process.pid
        assert replacement.process.returncode is not None

    asyncio.run(scenario())


def test_warm_worker_is_reaped_on_timeout_and_not_reused():
    async def scenario():
        async with await runner(timeout=1) as workflow:
            await workflow.run("return 1;", [TOOL])
            expired = workflow._idle[0]
            with pytest.raises(GatewayError, match="deadline"):
                await workflow.run("while (true) {}", [TOOL])
            assert expired.process.returncode is not None
            assert await workflow.run("return 2;", [TOOL]) == 2
            assert workflow._idle[0].process.pid != expired.process.pid

    asyncio.run(scenario())


def test_workflow_scope_is_checked_before_partial_batch_dispatch():
    async def scenario():
        async with await runner() as workflow:
            upstream = workflow.gateway.sessions["github"]

            async def unexpected_call(*args):
                pytest.fail("An invalid batch must not dispatch any of its calls.")

            upstream.call_tool = unexpected_call
            with pytest.raises(GatewayError, match="outside its scope"):
                await workflow.run(
                    """
                    return invokeTools([
                      {tool_id: "github/read_pr", arguments: {number: 1}},
                      {tool_id: "github/write_pr", arguments: {}},
                    ]);
                    """,
                    [TOOL],
                )

    asyncio.run(scenario())


def test_cancellation_retires_worker_during_upstream_call():
    async def scenario():
        async with await runner() as workflow:
            await workflow.run("return 1;", [TOOL])
            cancelled_worker = workflow._idle[0]
            started = asyncio.Event()

            async def pending_call(*args):
                started.set()
                await asyncio.Future()

            workflow.gateway.sessions["github"].call_tool = pending_call
            run = asyncio.create_task(
                workflow.run('return invokeTool("github/read_pr", {number: 1});', [TOOL])
            )
            await asyncio.wait_for(started.wait(), timeout=2)
            run.cancel()
            with pytest.raises(asyncio.CancelledError):
                await run
            assert cancelled_worker.process.returncode is not None
            assert await workflow.run("return 2;", [TOOL]) == 2

    asyncio.run(scenario())


def test_exited_idle_worker_is_replaced_before_next_run():
    async def scenario():
        async with await runner() as workflow:
            await workflow.run("return 1;", [TOOL])
            dead_worker = workflow._idle[0]
            await dead_worker.close()
            assert await workflow.run("return 2;", [TOOL]) == 2
            assert workflow._idle[0].process.pid != dead_worker.process.pid

    asyncio.run(scenario())


def test_call_report_keeps_timeout_when_script_returns_empty_list():
    class SlowGitHubFixture(GitHubFixture):
        async def call_tool(self, name, arguments):
            if arguments["number"] == 3:
                raise TimeoutError
            return await super().call_tool(name, arguments)

    async def scenario():
        gateway = Gateway({"github": SlowGitHubFixture()}, {"github": frozenset({"read_pr"})})
        await gateway.discover()
        async with WorkflowRunner(gateway) as workflow:
            response = await workflow.run(
                """
                invokeTools([1, 2, 3].map(number => ({
                  tool_id: "github/read_pr", arguments: {number},
                })));
                return [];
                """,
                [TOOL],
                include_call_report=True,
            )
        assert response == {
            "result": [],
            "call_report": {
                "attempted": 3,
                "succeeded": 2,
                "failed": 1,
                "failures": [{"call": 3, "tool_id": TOOL, "error": "The upstream call timed out."}],
            },
        }

    asyncio.run(scenario())

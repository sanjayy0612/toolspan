import asyncio
import math

import pytest
from mcp.types import CallToolResult, ListToolsResult, TextContent, Tool

from toolspan.embedded import HostConnection, open_executor
from toolspan.gateway import Gateway, GatewayError
from toolspan.limits import Limits
from toolspan.server import connect_gateway
from toolspan.workflow import WorkflowRunner

TOOL = "fixture/read"
KIB = 1024
MIB = 1024 * KIB
CALLS = """
const calls = (sizes, char = "x") => sizes.map((size) => (
  {tool_id: "fixture/read", arguments: {size, char}}));
"""


class Upstream:
    """Return `size` characters, optionally after waiting for the test to release the call."""

    def __init__(self):
        self.dispatched = []
        self.started = 0
        self.release = asyncio.Event()

    async def list_tools(self, cursor=None):
        return ListToolsResult(tools=[Tool(name="read", inputSchema={"type": "object"})])

    async def call_tool(self, name, arguments):
        self.dispatched.append(arguments)
        if arguments.get("wait"):
            self.started += 1
            await self.release.wait()
        text = arguments.get("char", "x") * arguments.get("size", 1)
        return CallToolResult(content=[TextContent(type="text", text=text)])

    async def wait_for(self, count):
        async with asyncio.timeout(5):
            while self.started < count:
                await asyncio.sleep(0.01)


async def open_runner(timeout=None, **limits):
    gateway = Gateway({"fixture": Upstream()}, {"fixture": frozenset({"read"})}, Limits(**limits))
    await gateway.discover()
    return WorkflowRunner(gateway, timeout=timeout)


def scenario(body, **options):
    async def main():
        async with await open_runner(**options) as runner:
            return await body(runner, runner.gateway.sessions["fixture"])

    return asyncio.run(main())


def test_defaults():
    assert Limits() == Limits(
        result_bytes=64 * KIB,
        guest_result_bytes=2 * MIB,
        guest_batch_bytes=4 * MIB,
        guest_heap_bytes=64 * MIB,
        workflow_timeout_seconds=45,
        queue_timeout_seconds=15,
        max_calls=16,
    )


@pytest.mark.parametrize(
    "values",
    [
        {"result_bytes": 0},
        {"guest_batch_bytes": -1},
        {"max_calls": True},
        {"max_calls": 1.5},
        {"guest_result_bytes": "2 MiB"},
        {"guest_heap_bytes": 2**32},
        {"queue_timeout_seconds": 0},
        {"workflow_timeout_seconds": math.inf},
        {"workflow_timeout_seconds": math.nan},
    ],
)
def test_invalid_values_name_the_limit(values):
    with pytest.raises((TypeError, ValueError), match=next(iter(values))):
        Limits(**values)


def test_config_table_sets_limits_and_rejects_unknown_keys(tmp_path):
    config = tmp_path / "toolspan.toml"

    async def load(text):
        config.write_text(text)
        async with connect_gateway(config) as gateway:
            return gateway.limits

    assert asyncio.run(load("[connectors]\n")) == Limits()
    text = "[limits]\nmax_calls = 4\nworkflow_timeout_seconds = 30\n[connectors]\n"
    assert asyncio.run(load(text)) == Limits(max_calls=4, workflow_timeout_seconds=30)
    with pytest.raises(ValueError, match="max_call, timeout"):
        asyncio.run(load("[limits]\ntimeout = 1\nmax_call = 4\n[connectors]\n"))
    with pytest.raises(TypeError, match=r"\[limits\] must be a table"):
        asyncio.run(load("limits = 4\n[connectors]\n"))


def test_embedded_executor_accepts_limits():
    async def main():
        upstream = Upstream()
        connection = HostConnection(upstream.list_tools, upstream.call_tool)
        async with open_executor(
            {"fixture": connection}, {"fixture": frozenset({"read"})}, limits=Limits(max_calls=1)
        ) as runner:
            with pytest.raises(GatewayError, match="call budget of 1"):
                await runner.run(CALLS + "return invokeTools(calls([1, 1]));", [TOOL])
            with pytest.raises(GatewayError, match="size limit"):
                await runner.gateway.invoke_tool(TOOL, {"size": 64 * KIB})

    asyncio.run(main())


def test_runner_timeout_overrides_only_the_deadline():
    async def main():
        runner = await open_runner(timeout=3, max_calls=2)
        assert runner.limits == Limits(workflow_timeout_seconds=3, max_calls=2)
        assert (await open_runner()).limits == Limits()

    asyncio.run(main())


def test_workflow_reduces_a_result_the_direct_path_rejects():
    async def body(runner, upstream):
        with pytest.raises(GatewayError, match="size limit"):
            await runner.gateway.invoke_tool(TOOL, {"size": 100 * KIB})
        code = 'return invokeTool("fixture/read", {size: 102400}).result.content[0].text.length;'
        assert await runner.run(code, [TOOL]) == 100 * KIB
        with pytest.raises(GatewayError, match="exceeds 64 KiB"):
            await runner.run('return invokeTool("fixture/read", {size: 102400});', [TOOL])

    scenario(body)


def test_five_60_kb_results_reach_the_guest():
    async def body(runner, upstream):
        code = CALLS + "return invokeTools(calls(Array(5).fill(60000))).map((r) => r.ok);"
        assert await runner.run(code, [TOOL]) == [True] * 5

    scenario(body)


def test_single_result_over_the_guest_limit_fails_alone():
    async def body(runner, upstream):
        code = CALLS + "return invokeTools(calls([3000, 10])).map((r) => r.error ?? r.ok);"
        error, ok = await runner.run(code, [TOOL])
        assert "size limit" in error
        assert ok is True

    scenario(body, guest_result_bytes=2000)


def test_batch_overflow_fails_only_the_items_that_do_not_fit_in_request_order():
    async def body(runner, upstream):
        code = (
            CALLS
            + "return invokeTools(calls([4000, 4000, 4000, 100])).map((r) => r.error ?? r.ok);"
        )
        for _ in range(3):
            first, second, third, fourth = await runner.run(code, [TOOL])
            assert [first, second, fourth] == [True] * 3
            assert "batch size limit" in third

    scenario(body, guest_batch_bytes=9000)


def test_call_budget_error_is_catchable_and_dispatches_nothing():
    async def body(runner, upstream):
        code = (
            CALLS
            + """
            invokeTools(calls([1]));
            let caught;
            try { invokeTools(calls([1, 1, 1])); } catch (error) { caught = error.message; }
            return [caught, invokeTools(calls([1, 1])).length];
            """
        )
        caught, delivered = await runner.run(code, [TOOL])
        assert "call budget of 3" in caught and "2 remaining" in caught
        assert delivered == 2
        assert len(upstream.dispatched) == 3

    scenario(body, max_calls=3)


def test_guest_that_keeps_catching_budget_errors_is_stopped():
    async def body(runner, upstream):
        code = CALLS + "while (true) { try { invokeTools(calls([1, 1])); } catch {} }"
        with pytest.raises(GatewayError, match="kept calling tools"):
            await runner.run(code, [TOOL])
        assert upstream.dispatched == []
        assert runner._idle == []
        assert await runner.run("return 1;", [TOOL]) == 1

    scenario(body, max_calls=1)


@pytest.mark.parametrize(
    ("batch", "message"),
    [
        ('Array(17).fill({tool_id: "fixture/write", arguments: {}})', "outside its scope"),
        ('[{tool_id: "fixture/read", arguments: 7}]', "malformed"),
        ("[]", "at least one call"),
        ("7", "at least one call"),
    ],
)
def test_out_of_scope_or_malformed_batches_stay_fatal(batch, message):
    async def body(runner, upstream):
        with pytest.raises(GatewayError, match=message):
            await runner.run(f'try {{ invokeTools({batch}); }} catch {{}} return "no";', [TOOL])
        assert upstream.dispatched == []

    scenario(body)


def test_oversized_guest_request_is_a_clear_error():
    async def body(runner, upstream):
        with pytest.raises(GatewayError, match="tool call request exceeds 256 KiB"):
            await runner.run(
                'return invokeTool("fixture/read", {pad: "x".repeat(300000)});', [TOOL]
            )
        assert upstream.dispatched == []
        assert await runner.run("return 1;", [TOOL]) == 1

    scenario(body)


def test_escaped_output_up_to_a_raised_limit_fits_the_wire():
    async def body(runner, upstream):
        result = await runner.run(r'return "\"".repeat(250000);', [TOOL])
        assert len(result) == 250000

    scenario(body, result_bytes=512 * KIB)


WAIT = 'return invokeTool("fixture/read", {wait: true}).ok;'


def test_queue_timeout_has_its_own_error_and_leaks_no_slot():
    async def body(runner, upstream):
        busy = [asyncio.create_task(runner.run(WAIT, [TOOL])) for _ in range(2)]
        await upstream.wait_for(2)
        with pytest.raises(GatewayError, match="waited .* for a free worker"):
            await runner.run("return 1;", [TOOL])
        cancelled = asyncio.create_task(runner.run("return 1;", [TOOL]))
        await asyncio.sleep(0.05)
        cancelled.cancel()
        with pytest.raises(asyncio.CancelledError):
            await cancelled
        upstream.release.set()
        assert await asyncio.gather(*busy) == [True, True]

        # Both slots are usable at once, and there are still only two.
        upstream.release.clear()
        upstream.started = 0
        again = [asyncio.create_task(runner.run(WAIT, [TOOL])) for _ in range(2)]
        await upstream.wait_for(2)
        with pytest.raises(GatewayError, match="free worker"):
            await runner.run("return 1;", [TOOL])
        upstream.release.set()
        assert await asyncio.gather(*again) == [True, True]

    scenario(body, queue_timeout_seconds=0.3)


def test_queue_wait_does_not_consume_the_execution_deadline():
    async def body(runner, upstream):
        busy = [asyncio.create_task(runner.run(WAIT, [TOOL])) for _ in range(2)]
        await upstream.wait_for(2)
        code = "const end = Date.now() + 1200; while (Date.now() < end) {} return 1;"
        queued = asyncio.create_task(runner.run(code, [TOOL]))
        await asyncio.sleep(1.2)
        upstream.release.set()
        assert await queued == 1
        assert await asyncio.gather(*busy) == [True, True]

    scenario(body, timeout=2)


@pytest.mark.parametrize("char", ["x", "é", "漢", "😀", "\u2028"])
def test_full_size_batch_parses_in_the_guest_and_the_worker_is_reused(char):
    wire = len(char.encode("utf-16-le")) // 2 * 6 if ord(char) > 127 else 1
    size = (2 * MIB - KIB) // wire

    async def body(runner, upstream):
        await runner.run("return 1;", [TOOL])
        worker = runner._idle[0]
        code = CALLS + (
            f"const rows = invokeTools(calls([{size}, {size}], {char!r}));"
            "return rows.map((r) => [...r.result.content[0].text].length);"
        )
        assert await runner.run(code, [TOOL]) == [size, size]
        assert runner._idle == [worker]
        assert await runner.run("return 2;", [TOOL]) == 2
        assert worker.completed_runs == 3

    scenario(body)


def test_guest_heap_limit_reaches_the_worker():
    code = 'return "x".repeat(12 * 1024 * 1024).length;'

    async def allowed(runner, upstream):
        assert await runner.run(code, [TOOL]) == 12 * MIB

    async def denied(runner, upstream):
        with pytest.raises(GatewayError, match="out of memory"):
            await runner.run(code, [TOOL])

    scenario(allowed)
    scenario(denied, guest_heap_bytes=4 * MIB)


def test_guest_heap_limit_bounds_the_total_of_small_allocations():
    async def body(runner, upstream):
        code = """
        const rows = [];
        let error;
        try { while (rows.length < 4000) rows.push("x".repeat(100000) + rows.length); }
        catch (caught) { error = caught.message; }
        const count = rows.length;
        rows.length = 0;
        return {count, error, ok: invokeTool("fixture/read", {}).ok};
        """
        for _ in range(2):
            result = await runner.run(code, [TOOL])
            assert result["error"] == "out of memory" and result["ok"] is True
            assert result["count"] < 400
        assert runner._idle[0].completed_runs == 2

    scenario(body, guest_heap_bytes=16 * MIB)


@pytest.mark.parametrize(("keep", "dispatched"), [("0", 0), ("5", 1)])
def test_full_guest_heap_fails_a_call_clearly_instead_of_hanging(keep, dispatched):
    async def body(runner, upstream):
        code = f"""
        const rows = [];
        try {{ while (true) rows.push("x".repeat(100000) + rows.length); }} catch {{}}
        rows.length -= {keep};
        return invokeTool("fixture/read", {{size: 2000000}}).ok;
        """
        with pytest.raises(GatewayError, match="guest heap is full"):
            await runner.run(code, [TOOL])
        assert len(upstream.dispatched) == dispatched
        assert runner._idle == []
        assert await runner.run("return 1;", [TOOL]) == 1

    scenario(body, timeout=10)


def test_worker_is_retired_after_a_deadline_during_an_upstream_call():
    async def body(runner, upstream):
        await runner.run("return 1;", [TOOL])
        expired = runner._idle[0]
        with pytest.raises(GatewayError, match="deadline"):
            await runner.run(WAIT, [TOOL])
        assert expired.process.returncode is not None
        assert runner._idle == []
        assert await runner.run("return 2;", [TOOL]) == 2

    scenario(body, timeout=1)

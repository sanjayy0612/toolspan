import asyncio
import json
import stat
from contextlib import closing

import pytest
from mcp.types import CallToolResult
from test_approval import MERGE, READ, SCRIPT, Upstream

from toolspan.approval import ApprovalLog
from toolspan.embedded import open_executor
from toolspan.limits import Limits
from toolspan.server import connect_gateway, load_approval_log, load_connectors


async def yes(tool_id, arguments):
    return True


async def no(tool_id, arguments):
    return False


async def silent(tool_id, arguments):
    await asyncio.Future()


def executor(upstream, approve, log):
    return open_executor(
        {"github": upstream},
        {"github": frozenset({"read"})},
        limits=Limits(approval_timeout_seconds=0.2),
        ask_tools={"github": frozenset({"merge"})},
        approve=approve,
        approval_log=log,
    )


def run(path, approve, *, upstream=None, code=SCRIPT, log_type=ApprovalLog):
    upstream = upstream or Upstream()

    async def scenario():
        with closing(log_type(path)) as log:
            async with executor(upstream, approve, log) as runner:
                return await runner.run(code, [READ, MERGE])

    return upstream, asyncio.run(scenario()), entries(path)


def entries(path):
    return [json.loads(line) for line in path.read_text().splitlines()]


def events(log):
    return [entry["event"] for entry in log]


def test_an_approved_action_is_recorded_before_it_runs(tmp_path):
    path = tmp_path / "log"
    seen = []

    class Watching(Upstream):
        async def call_tool(self, name, arguments):
            seen.append((name, events(entries(path))))
            return await super().call_tool(name, arguments)

    _, result, log = run(path, yes, upstream=Watching())
    assert result == [True, True, None]
    assert seen == [("read", []), ("merge", ["asked", "approved"])]
    assert events(log) == ["asked", "approved", "succeeded"]
    assert (log[0]["tool"], log[0]["arguments"]) == (MERGE, {"n": 1})
    assert len({entry["request"] for entry in log}) == 1
    assert all(entry["time"].endswith("+00:00") for entry in log)
    assert stat.S_IMODE(path.stat().st_mode) == 0o600
    run(path, yes)
    assert events(entries(path)) == ["asked", "approved", "succeeded"] * 2


@pytest.mark.parametrize(
    ("approve", "reason"), [(no, "declined"), (silent, "No one answered"), (None, "cannot ask")]
)
def test_refusals_are_recorded_with_a_reason(tmp_path, approve, reason):
    upstream, _, log = run(tmp_path / "log", approve)
    assert events(log) == ["asked", "refused"]
    assert reason in log[1]["reason"]
    assert upstream.log == [("read", 1)]


def test_long_arguments_are_not_stored(tmp_path):
    code = 'return invokeTool("github/merge", {n: 1, note: "x".repeat(5000)}).ok;'
    _, _, log = run(tmp_path / "log", yes, code=code)
    assert events(log) == ["asked", "refused"]
    assert "arguments" not in log[0]
    assert "xxx" not in json.dumps(log)


def test_failures_after_approval_are_told_apart(tmp_path):
    lost = Upstream()
    lost.failure = OSError("PRIVATE-VALUE")
    _, _, log = run(tmp_path / "lost", yes, upstream=lost)
    assert events(log) == ["asked", "approved", "error"]
    assert "may or may not have happened" in log[2]["reason"]
    assert "PRIVATE" not in json.dumps(log)

    class Rejecting(Upstream):
        async def call_tool(self, name, arguments):
            return CallToolResult(content=[], isError=True)

    _, _, log = run(tmp_path / "rejected", yes, upstream=Rejecting())
    assert events(log) == ["asked", "approved", "rejected"]

    async def scenario():
        async def remove(tool_id, arguments):
            del runner.gateway.catalog[MERGE]
            return True

        with closing(ApprovalLog(tmp_path / "removed")) as log:
            async with executor(Upstream(), remove, log) as runner:
                await runner.run(SCRIPT, [READ, MERGE])

    asyncio.run(scenario())
    assert events(entries(tmp_path / "removed")) == ["asked", "approved", "not_run"]


@pytest.mark.parametrize("during_call", [False, True])
def test_cancellation_is_recorded(tmp_path, during_call):
    path = tmp_path / "log"

    async def scenario():
        started = asyncio.Event()

        async def approve(tool_id, arguments):
            if not during_call:
                started.set()
                await asyncio.Future()
            return True

        class Slow(Upstream):
            async def call_tool(self, name, arguments):
                if name == "merge":
                    started.set()
                    await asyncio.Future()
                return await super().call_tool(name, arguments)

        with closing(ApprovalLog(path)) as log:
            async with executor(Slow(), approve, log) as runner:
                task = asyncio.create_task(runner.run(SCRIPT, [READ, MERGE]))
                await asyncio.wait_for(started.wait(), 5)
                task.cancel()
                with pytest.raises(asyncio.CancelledError):
                    await task

    asyncio.run(scenario())
    log = entries(path)
    assert events(log) == (["asked", "approved", "error"] if during_call else ["asked", "refused"])
    assert "cancelled" in log[-1]["reason"]
    assert ("may or may not" in log[-1]["reason"]) == during_call


@pytest.mark.parametrize("broken", ["asked", "approved", "succeeded"])
def test_an_action_runs_only_if_its_request_and_approval_were_saved(tmp_path, broken):
    asked = []

    async def approve(tool_id, arguments):
        asked.append(tool_id)
        return True

    class Full(ApprovalLog):
        def write(self, request, event, **details):
            if event == broken:
                raise OSError("disk full")
            super().write(request, event, **details)

    upstream, result, _ = run(tmp_path / "log", approve, log_type=Full)
    ran = broken == "succeeded"
    assert result[1] is ran
    assert (("merge", 1) in upstream.log) is ran
    assert bool(asked) == (broken != "asked")
    if not ran:
        assert "log could not be written" in result[2]


def test_configuration_opens_the_log_beside_the_config_file(tmp_path):
    path = tmp_path / "toolspan.toml"
    table = (
        '[connectors.github]\nurl = "https://x.invalid"\nread_tools = []\ntoken_env = "NONE_X"\n'
    )

    async def connect():
        async with connect_gateway(path) as gateway:
            return gateway.approval_log

    path.write_text(table)
    assert asyncio.run(connect()) is None
    path.write_text('approval_log = "log.jsonl"\n' + table)
    assert asyncio.run(connect()) is not None
    assert (tmp_path / "log.jsonl").exists()

    path.write_text("approval_log = 3\n" + table)
    with pytest.raises(ValueError, match="file path"):
        load_approval_log(path)
    # Written below a table, the key would otherwise be ignored and nothing recorded.
    path.write_text(table + 'approval_log = "log.jsonl"\n')
    with pytest.raises(ValueError, match="before the first"):
        load_connectors(path)
    path.write_text('approval_log = "missing/log.jsonl"\n' + table)
    with pytest.raises(FileNotFoundError):
        asyncio.run(connect())

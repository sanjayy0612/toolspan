import asyncio
import json
import sys

import pytest
from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client
from mcp.types import CallToolResult, ElicitResult, ListToolsResult, TextContent, Tool

from toolspan.connectors import Connector, ConnectorConfig, SessionLost
from toolspan.embedded import open_executor
from toolspan.gateway import GatewayError
from toolspan.limits import Limits
from toolspan.server import load_connectors

READ, MERGE = "github/read", "github/merge"
SCRIPT = """
const read = invokeTool("github/read", {n: 1});
const merge = invokeTool("github/merge", {n: 1});
return [read.ok, merge.ok, merge.error || null];
"""


class Upstream:
    def __init__(self):
        self.log = []
        self.failure = None
        self.tools = ["read", "merge"]

    async def list_tools(self, cursor=None):
        schema = {"type": "object", "properties": {"n": {"type": "integer"}}}
        return ListToolsResult(tools=[Tool(name=n, inputSchema=schema) for n in self.tools])

    async def call_tool(self, name, arguments):
        self.log.append((name, arguments.get("n")))
        if self.failure and name == "merge":
            raise self.failure
        return CallToolResult(content=[TextContent(type="text", text="ok")])


def run(code, approve, *, limits=None, upstream=None, tools=(READ, MERGE)):
    upstream = upstream or Upstream()

    async def scenario():
        async with open_executor(
            {"github": upstream},
            {"github": frozenset({"read"})},
            limits=limits,
            ask_tools={"github": frozenset({"merge"})},
            approve=approve,
        ) as runner:
            result = await runner.run(code, list(tools))
            assert await runner.run("return 1;", [READ]) == 1
            return result

    return upstream, asyncio.run(scenario())


def test_script_pauses_then_continues_without_repeating_anything():
    upstream = Upstream()
    seen = []

    async def approve(tool_id, arguments):
        seen.append((tool_id, arguments, list(upstream.log)))
        return True

    code = """
    const first = invokeTool("github/read", {n: 1}).ok;
    const merges = [1, 2].map((n) => invokeTool("github/merge", {n}).ok);
    return [first, ...merges, invokeTool("github/read", {n: 2}).ok];
    """
    _, result = run(code, approve, upstream=upstream)
    assert result == [True] * 4
    assert seen == [
        (MERGE, {"n": 1}, [("read", 1)]),
        (MERGE, {"n": 2}, [("read", 1), ("merge", 1)]),
    ]
    assert upstream.log == [("read", 1), ("merge", 1), ("merge", 2), ("read", 2)]


@pytest.mark.parametrize("answer", [False, None, "yes", 1])
def test_anything_but_true_stops_the_action_and_the_script_goes_on(answer):
    async def approve(tool_id, arguments):
        return answer

    upstream, (read, merge, error) = run(SCRIPT, approve)
    assert (read, merge) == (True, False)
    assert "declined" in error
    assert upstream.log == [("read", 1)]


def test_missing_broken_and_unanswered_approvals_refuse_the_call():
    async def broken(tool_id, arguments):
        raise RuntimeError("PRIVATE-VALUE")

    async def silent(tool_id, arguments):
        await asyncio.Future()

    for approve, message in (
        (None, "cannot ask"),
        (broken, "request failed"),
        (silent, "No one answered"),
    ):
        upstream, result = run(SCRIPT, approve, limits=Limits(approval_timeout_seconds=0.2))
        assert result[1] is False
        assert message in result[2]
        assert "PRIVATE" not in result[2]
        assert upstream.log == [("read", 1)]


def test_waiting_for_a_person_does_not_use_the_workflow_deadline():
    async def approve(tool_id, arguments):
        await asyncio.sleep(1.5)
        return True

    code = SCRIPT.replace("return [", "for (let i = 0; i < 200000; i++); return [")
    _, result = run(code, approve, limits=Limits(workflow_timeout_seconds=1))
    assert result == [True, True, None]


def test_the_deadline_still_applies_after_an_approval_and_reports_the_action():
    async def approve(tool_id, arguments):
        return True

    code = 'invokeTool("github/merge", {n: 1}); while (true) {}'
    with pytest.raises(GatewayError, match=r"deadline.*already approved.*github/merge"):
        run(code, approve, limits=Limits(workflow_timeout_seconds=1))


def test_a_script_error_after_an_action_warns_against_running_it_again():
    async def approve(tool_id, arguments):
        return True

    with pytest.raises(GatewayError, match=r"ReferenceError.*already approved.*github/merge"):
        run('invokeTool("github/merge", {n: 1}); return missing;', approve)


def test_batched_actions_are_asked_one_at_a_time_and_decided_separately():
    waiting = 0

    async def approve(tool_id, arguments):
        nonlocal waiting
        waiting += 1
        assert waiting == 1
        await asyncio.sleep(0.4)
        waiting -= 1
        return arguments["n"] != 2

    code = """return invokeTools([1, 2, 3].map((n) => (
        {tool_id: "github/merge", arguments: {n}}))).map((reply) => reply.ok);"""
    limits = Limits(approval_timeout_seconds=1, workflow_timeout_seconds=1)
    upstream, result = run(code, approve, limits=limits)
    assert result == [True, False, True]
    assert sorted(upstream.log) == [("merge", 1), ("merge", 3)]


def test_unreviewable_arguments_are_refused_without_asking():
    async def approve(tool_id, arguments):
        pytest.fail("A person cannot review this much text.")

    code = 'return invokeTool("github/merge", {n: 1, note: "x".repeat(5000)}).error;'
    upstream, error = run(code, approve)
    assert "too long" in error
    assert upstream.log == []


def test_the_approver_cannot_change_what_runs_and_removed_tools_do_not_run():
    upstream = Upstream()

    async def approve(tool_id, arguments):
        arguments["n"] = 99
        return True

    run(SCRIPT, approve, upstream=upstream)
    assert upstream.log == [("read", 1), ("merge", 1)]

    async def scenario():
        async def remove(tool_id, arguments):
            del runner.gateway.catalog[MERGE]
            return True

        other = Upstream()
        async with open_executor(
            {"github": other},
            {"github": frozenset({"read"})},
            ask_tools={"github": frozenset({"merge"})},
            approve=remove,
        ) as runner:
            result = await runner.run(SCRIPT, [READ, MERGE])
        assert "unavailable" in result[2]
        assert other.log == [("read", 1)]

    asyncio.run(scenario())


def test_failed_actions_report_an_unknown_outcome():
    async def approve(tool_id, arguments):
        return True

    upstream = Upstream()
    upstream.failure = OSError("private")
    _, result = run(SCRIPT, approve, upstream=upstream)
    assert "may or may not have happened" in result[2]
    assert upstream.log.count(("merge", 1)) == 1


def test_cancelling_while_waiting_runs_nothing():
    async def scenario():
        upstream = Upstream()
        asked = asyncio.Event()

        async def approve(tool_id, arguments):
            asked.set()
            await asyncio.Future()

        async with open_executor(
            {"github": upstream},
            {"github": frozenset({"read"})},
            ask_tools={"github": frozenset({"merge"})},
            approve=approve,
        ) as runner:
            task = asyncio.create_task(runner.run(SCRIPT, [READ, MERGE]))
            await asyncio.wait_for(asked.wait(), 5)
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task
            assert upstream.log == [("read", 1)]
            assert await runner.run("return 1;", [READ]) == 1

    asyncio.run(scenario())


@pytest.mark.parametrize(("tool", "attempts"), [("read", 2), ("merge", 1)])
def test_only_reads_are_retried_after_a_lost_session(tool, attempts, monkeypatch):
    sent = []

    class LostLink:
        session = None

        async def run(self, request):
            request.close()
            sent.append(tool)
            raise SessionLost(True)

    async def scenario():
        config = ConnectorConfig(
            "up", "https://unused.invalid", frozenset({"read"}), frozenset({"merge"})
        )
        connector = Connector(config)
        monkeypatch.setattr(Connector, "problem", None)
        monkeypatch.setattr(Connector, "_withdraw", lambda self, link: None)
        connector._link = LostLink()
        connector._link.session = Upstream()
        connector._failure = "x"
        with pytest.raises(GatewayError) as caught:
            await connector.call_tool(tool, {})
        assert ("may or may not" in str(caught.value)) == (tool == "merge")

    monkeypatch.setattr(Connector, "connected", True)
    asyncio.run(scenario())
    assert len(sent) == attempts


def test_configuration_separates_reads_from_actions(tmp_path):
    path = tmp_path / "toolspan.toml"
    base = '[connectors.github]\nurl = "https://x.invalid"\nread_tools = ["read"]\n'
    path.write_text(base + 'ask_tools = ["merge"]\n')
    assert load_connectors(path)[0].ask_tools == {"merge"}
    for bad in ('ask_tools = ["read"]\n', 'ask_tools = "merge"\n'):
        path.write_text(base + bad)
        with pytest.raises(ValueError, match="ask_tools"):
            load_connectors(path)


DEMO = """
const text = (reply) => JSON.parse(reply.result.content[0].text);
const pulls = text(invokeTool("github/list_pull_requests", {})).pull_requests;
const checks = invokeTools(pulls.map(({number}) => (
  {tool_id: "github/get_checks", arguments: {number}}))).map(text);
const green = checks.find((check) => check.conclusion === "success").number;
const merge = invokeTool("github/merge_pull_request", {number: green});
return {green, merged: merge.ok, error: merge.error || null};
"""


@pytest.mark.parametrize(
    ("answer", "merged"),
    [
        (ElicitResult(action="accept", content={"approve": True}), True),
        (ElicitResult(action="accept", content={"approve": False}), False),
        (ElicitResult(action="accept"), False),
        (ElicitResult(action="decline"), False),
        (ElicitResult(action="cancel"), False),
        (None, False),
    ],
)
def test_demo_server_asks_through_the_host_over_stdio(tmp_path, answer, merged):
    journal = tmp_path / "journal"
    asked = []

    async def person(context, params):
        # Codex cancels a form that has any other key, without showing it.
        assert params.requestedSchema.keys() <= {"type", "properties", "required"}
        asked.append((params.message, journal.read_text()))
        return answer

    async def scenario():
        params = StdioServerParameters(
            command=sys.executable,
            args=["-m", "examples.approval_server", "--journal", str(journal)],
        )
        async with (
            asyncio.timeout(20),
            stdio_client(params) as (read, write),
            ClientSession(read, write, elicitation_callback=person if answer else None) as session,
        ):
            await session.initialize()
            found = await session.call_tool("find_tools", {"query": "merge pull request"})
            entry = json.loads(found.content[0].text)
            assert (entry["id"], entry["needs_approval"]) == ("github/merge_pull_request", True)
            tools = [f"github/{n}" for n in ("list_pull_requests", "get_checks", entry["id"][7:])]
            reply = await session.call_tool("run_workflow", {"code": DEMO, "tool_ids": tools})
            assert not reply.isError
            return json.loads(reply.content[0].text)["result"]

    result = asyncio.run(scenario())
    assert (result["green"], result["merged"]) == (102, merged)
    lines = journal.read_text().splitlines()
    assert lines.count("MERGE 102") == merged
    assert len(lines) == 6 + merged
    if answer and answer.action == "cancel":
        assert "closed without an answer" in result["error"]
    if answer:
        ((message, before),) = asked
        assert "github/merge_pull_request" in message and '"number": 102' in message
        assert "MERGE" not in before

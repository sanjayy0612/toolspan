import asyncio
import hashlib
import json
from itertools import count

import pytest

from benchmarks.codex_model import (
    experiment,
    parse_args,
    require_failures,
    schedule,
    score,
    summarize,
    task_prompt,
)
from benchmarks.github_prs import CHECK, FAILURES, LIST, direct, workflow_code
from benchmarks.pinned_prs import EXPECTED, OWNER, QUERY, REPO, PinnedUpstream
from benchmarks.surface import ALLOWED, definitions, open_toolspan, texts
from toolspan.gateway import Gateway
from toolspan.server import build_server

LIST_NAME, CHECK_NAME = LIST.split("/")[1], CHECK.split("/")[1]
USAGE = {"inputTokens": 100, "cachedInputTokens": 40, "outputTokens": 10, "totalTokens": 110}


def checks(number, **extra):
    return {
        "owner": OWNER,
        "repo": REPO,
        "method": "get_check_runs",
        "pullNumber": number,
        **extra,
    }


def read(name, arguments):
    return asyncio.run(PinnedUpstream().call_tool(name, arguments))


class FakeCodex:
    """Stand in for Codex App Server with a scripted agent instead of a model."""

    def __init__(self, agent):
        self.agent = agent
        self.events = asyncio.Queue()
        self.ids = count(1)
        self.replies = {}
        self.threads = {}
        self.prompts = []
        self.interrupted = []
        self.tasks = []

    async def rpc(self, method, params):
        if method == "thread/start":
            thread_id = f"thread-{len(self.threads)}"
            self.threads[thread_id] = params
            return {"model": "fake", "thread": {"id": thread_id}}
        if method == "turn/start":
            self.prompts.append(params["input"][0]["text"])
            self.tasks.append(asyncio.create_task(self.turn(params["threadId"])))
            return {"turn": {"id": "turn"}}
        assert method == "turn/interrupt"
        self.interrupted.append(params["threadId"])
        return {}

    async def turn(self, thread_id):
        async def call(name, arguments):
            request_id = f"call-{next(self.ids)}"
            self.replies[request_id] = asyncio.get_running_loop().create_future()
            self.events.put_nowait(
                {
                    "id": request_id,
                    "method": "item/tool/call",
                    "params": {"threadId": thread_id, "tool": name, "arguments": arguments},
                }
            )
            return await self.replies[request_id]

        def notify(method, **params):
            self.events.put_nowait({"method": method, "params": {"threadId": thread_id, **params}})

        tools = {tool["name"] for tool in self.threads[thread_id]["dynamicTools"]}
        try:
            answer = await self.agent(tools, call)
        except RuntimeError as exc:
            notify("turn/completed", turn={"status": "failed", "error": {"message": str(exc)}})
            return
        notify("item/completed", item={"type": "agentMessage", "text": answer})
        notify("thread/tokenUsage/updated", tokenUsage={"total": USAGE})
        notify("turn/completed", turn={"status": "completed"})

    async def send(self, message):
        self.replies[message["id"]].set_result(message["result"])

    async def receive(self):
        return await self.events.get()


def trial(agent, **options):
    async def scenario():
        codex = FakeCodex(agent)
        rows, summary = await experiment(
            PinnedUpstream(),
            codex.rpc,
            codex.send,
            codex.receive,
            query=QUERY,
            **{"model": None, "pairs": 1, "timeout": 20, **options},
        )
        for task in codex.tasks:
            task.cancel()
        return codex, rows, summary

    return asyncio.run(scenario())


async def capable_agent(tools, call):
    if "run_workflow" in tools:
        assert (await call("find_tools", {"query": "pull request"}))["success"]
        reply = await call(
            "run_workflow", {"code": workflow_code(QUERY), "tool_ids": [LIST, CHECK]}
        )
        return json.dumps({"failures": json.loads(reply["contentItems"][0]["text"])["result"]})
    reply = await call(LIST_NAME, QUERY)
    pulls = json.loads(reply["contentItems"][0]["text"])
    replies = await asyncio.gather(
        *(call(CHECK_NAME, checks(pull["number"], perPage=30)) for pull in pulls)
    )
    rows = [
        {
            "number": pull["number"],
            "failing_checks": sorted(
                run["name"]
                for run in json.loads(item["contentItems"][0]["text"])["check_runs"]
                if run.get("conclusion") in FAILURES
            ),
        }
        for pull, item in zip(pulls, replies, strict=True)
    ]
    return json.dumps({"failures": [row for row in rows if row["failing_checks"]]})


def test_toolspan_arm_exposes_exactly_what_the_server_ships(tmp_path):
    async def scenario():
        shipped = await build_server(tmp_path / "unused.toml").list_tools()
        async with open_toolspan(PinnedUpstream()) as session:
            return shipped, definitions((await session.list_tools()).tools)

    shipped, exposed = asyncio.run(scenario())
    assert [tool["name"] for tool in exposed] == ["find_tools", "invoke_tool", "run_workflow"]
    assert exposed == [
        {
            "type": "function",
            "name": tool.name,
            "description": tool.description,
            "inputSchema": tool.inputSchema,
        }
        for tool in shipped
    ]


def test_arms_get_the_same_prompt_without_recipes():
    codex, _, _ = trial(capable_agent)
    assert codex.prompts == [task_prompt(QUERY)] * 2
    first, second = codex.threads.values()
    assert {k: v for k, v in first.items() if k not in ("dynamicTools", "model")} == {
        k: v for k, v in second.items() if k not in ("dynamicTools", "model")
    }
    recipes = ("list_pull_requests", "pull_request_read", "get_check_runs", "perPage")
    recipes += ("run_workflow", "invokeTool", "check_runs", "JavaScript", "find_tools")
    sent = json.dumps([{**first, "dynamicTools": None}, codex.prompts])
    assert not [recipe for recipe in recipes if recipe in sent]


def test_schedule_alternates_which_arm_leads():
    assert schedule(3) == [
        (1, "direct"),
        (1, "toolspan"),
        (2, "toolspan"),
        (2, "direct"),
        (3, "direct"),
        (3, "toolspan"),
    ]


def test_defaults_use_the_fixture_and_pairs_are_only_bounded_below():
    assert parse_args([]).live is False
    assert parse_args(["--pairs", "12"]).pairs == 12
    with pytest.raises(SystemExit):
        parse_args(["--pairs", "0"])


@pytest.mark.parametrize(
    ("answer", "correct"),
    [
        (json.dumps({"failures": EXPECTED}), True),
        (json.dumps({"failures": EXPECTED[::-1]}), True),
        (json.dumps({"failures": EXPECTED[:1]}), False),
        (json.dumps({"failures": EXPECTED + EXPECTED[:1]}), False),
        (json.dumps({"failures": []}), False),
        (json.dumps({"failures": [{"number": 1}]}), False),
        (json.dumps({"failures": None}), False),
        ("[]", False),
        ("not json", False),
        (None, False),
    ],
)
def test_score(answer, correct):
    assert score(answer, EXPECTED) is correct


def test_empty_expected_answer_is_rejected_before_any_model_turn():
    with pytest.raises(ValueError, match="expected answer is empty"):
        require_failures([])

    async def scenario():
        codex = FakeCodex(capable_agent)
        passing = PinnedUpstream(only=[2315])
        with pytest.raises(ValueError, match="expected answer is empty"):
            await experiment(
                passing,
                codex.rpc,
                codex.send,
                codex.receive,
                query=QUERY,
                model=None,
                pairs=1,
                timeout=20,
            )
        assert not codex.threads

    asyncio.run(scenario())


def test_summary_keeps_failures_and_labels_successful_medians():
    def row(mode, success, total, latency, rejected=0):
        usage = total and {**USAGE, "totalTokens": total}
        return {
            "mode": mode,
            "success": success,
            "usage": usage,
            "latency_s": latency,
            "rejected_calls": [{}] * rejected,
        }

    summary = summarize(
        [
            row("direct", True, 100, 1),
            row("direct", True, 300, 3),
            row("direct", False, 900, 9, rejected=2),
            row("direct", False, None, 20),
            row("toolspan", False, None, 5),
        ]
    )
    arm = summary["direct"]
    assert (arm["runs"], arm["successes"], arm["success_rate"]) == (4, 2, 0.5)
    assert arm["rejected_calls"] == 2
    assert arm["median_all_runs"] == {
        "runs": 4,
        "runs_with_usage": 3,
        "input_tokens": 100,
        "cached_input_tokens": 40,
        "output_tokens": 10,
        "total_tokens": 300,
        "reasoning_output_tokens": None,
        "latency_s": 6,
    }
    assert arm["median_successful_runs"]["runs"] == 2
    assert arm["median_successful_runs"]["total_tokens"] == 200
    assert arm["median_successful_runs"]["latency_s"] == 2
    failed = summary["toolspan"]
    assert (failed["runs"], failed["success_rate"]) == (1, 0)
    assert failed["median_successful_runs"]["total_tokens"] is None
    assert failed["median_successful_runs"]["latency_s"] is None


def test_both_arms_can_solve_the_task_through_the_harness():
    _, rows, summary = trial(capable_agent, pairs=2)
    assert [(row["pair"], row["mode"]) for row in rows] == schedule(2)
    assert all(row["success"] and row["usage"] == USAGE for row in rows), rows
    assert all(row["upstream_calls"] == {LIST_NAME: 1, CHECK_NAME: 4} for row in rows)
    assert [row["agent_tool_calls"] for row in rows] == [5, 2, 2, 5]
    assert {arm: summary[arm]["success_rate"] for arm in summary} == {"direct": 1, "toolspan": 1}


def test_failed_runs_and_rejected_calls_are_reported_and_do_not_stop_the_benchmark():
    async def agent(tools, call):
        if "run_workflow" not in tools:
            raise RuntimeError("model overloaded")
        assert not (await call("list_pull_requests", QUERY))["success"]
        assert not (await call("run_workflow", {"code": "return nope;", "tool_ids": [LIST]}))[
            "success"
        ]
        assert not (await call("invoke_tool", {"tool_id": LIST, "arguments": {"page": 0}}))[
            "success"
        ]
        return json.dumps({"failures": []})

    _, rows, summary = trial(agent, pairs=2)
    assert len(rows) == 4
    assert not any(row["success"] for row in rows)
    assert rows[0]["status"] == "failed"
    assert rows[0]["error"] == "model overloaded"
    tools = [call["tool"] for call in rows[1]["rejected_calls"]]
    assert tools == ["list_pull_requests", "run_workflow", "invoke_tool"]
    assert "ReferenceError" in rows[1]["rejected_calls"][1]["error"]
    assert summary["toolspan"]["rejected_calls"] == 6
    assert rows[1]["upstream_rejections"] == 0
    assert summary["direct"]["runs"] == 2


def test_rejections_hidden_inside_a_workflow_are_recorded():
    async def agent(tools, call):
        if "run_workflow" in tools:
            code = f"return invokeTool({json.dumps(CHECK)}, {json.dumps(checks(1))}).ok;"
            assert (await call("run_workflow", {"code": code, "tool_ids": [CHECK]}))["success"]
        return json.dumps({"failures": []})

    _, rows, _ = trial(agent)
    assert [row["upstream_rejections"] for row in rows] == [0, 1]
    assert rows[1]["rejected_calls"] == []


def test_a_run_over_its_deadline_is_recorded_and_interrupted():
    async def agent(tools, call):
        if "run_workflow" in tools:
            await asyncio.sleep(60)
        return await capable_agent(tools, call)

    codex, rows, _ = trial(agent, timeout=1)
    assert [row["success"] for row in rows] == [True, False]
    assert "deadline" in rows[1]["error"]
    assert len(codex.interrupted) == 1


def test_hand_written_workflow_solves_the_fixture_through_the_shipped_tool():
    async def scenario():
        async with open_toolspan(PinnedUpstream()) as session:
            found = await session.call_tool("find_tools", {"query": "pull request checks"})
            assert {json.loads(text)["id"] for text in texts(found)} == {LIST, CHECK}
            result = await session.call_tool(
                "run_workflow", {"code": workflow_code(QUERY), "tool_ids": [LIST, CHECK]}
            )
            assert not result.isError, texts(result)
            assert json.loads(texts(result)[0])["result"] == EXPECTED

    asyncio.run(scenario())


def test_fixture_is_deterministic_and_matches_its_pinned_answer():
    async def snapshot():
        upstream = PinnedUpstream()
        replies = [await upstream.call_tool(LIST_NAME, {**QUERY, "state": "all", "perPage": 100})]
        for pull in json.loads(replies[0].content[0].text):
            replies.append(await upstream.call_tool(CHECK_NAME, checks(pull["number"])))
        gateway = Gateway({"github": upstream}, {"github": ALLOWED})
        await gateway.discover()
        expected, _, _ = await direct(gateway, QUERY)
        return [reply.model_dump_json() for reply in replies], expected

    first, expected = asyncio.run(snapshot())
    second, _ = asyncio.run(snapshot())
    assert first == second
    assert expected == EXPECTED
    digest = hashlib.sha256("\n".join(first).encode()).hexdigest()
    # Results from different fixture contents are not comparable. Update this deliberately.
    assert digest == "264f30a22db19c2e7485e0c5f5f465786b5fe47ec05031b620ece0d44c09424d"


def test_fixture_has_realistic_sizes_and_distinguishing_checks():
    pulls = json.loads(read(LIST_NAME, QUERY).content[0].text)
    assert len(pulls) == QUERY["perPage"] > len(EXPECTED) > 0
    assert all(1000 <= len(pull["body"]) <= 4500 for pull in pulls)
    seen = set()
    for pull in pulls:
        payload = json.loads(read(CHECK_NAME, checks(pull["number"])).content[0].text)
        assert 15 <= payload["total_count"] <= 30
        seen |= {run.get("conclusion") for run in payload["check_runs"]}
    assert {*FAILURES, "success", "skipped", "neutral", "cancelled", None} == seen


def test_fixture_honours_filters_and_rejects_bad_requests():
    everything = json.loads(
        read(LIST_NAME, {**QUERY, "state": "all", "perPage": 100}).content[0].text
    )
    still_open = json.loads(read(LIST_NAME, {**QUERY, "perPage": 100}).content[0].text)
    assert len(everything) > len(still_open) > QUERY["perPage"]
    narrow = read(LIST_NAME, {**QUERY, "fields": ["number"], "page": 2, "perPage": 2})
    assert json.loads(narrow.content[0].text) == [{"number": 2311}, {"number": 2307}]
    page = json.loads(read(CHECK_NAME, checks(2318, perPage=5, page=2)).content[0].text)
    assert len(page["check_runs"]) == 5 < page["total_count"]
    for name, arguments in (
        (LIST_NAME, {**QUERY, "repo": "elsewhere"}),
        (LIST_NAME, {**QUERY, "perPage": 1000}),
        (CHECK_NAME, checks(1)),
        (CHECK_NAME, {**checks(2318), "method": "get_diff"}),
    ):
        assert read(name, arguments).isError


def test_warehouse_workflow_reports_correct_model_usage():
    async def agent(tools, call):
        assert "run_workflow" in tools
        code = """
        const locations = invokeTool("inventory/list_locations", {}).data.locations;
        const replies = invokeTools(locations.map(location => ({
          tool_id: "inventory/read_stock", arguments: {location}
        })));
        return {shortfalls: replies.flatMap((reply, index) =>
          reply.data.items.filter(item => item.available < item.reorder_at)
            .map(({sku, available}) => ({location: locations[index], sku, available})))};
        """
        reply = await call(
            "run_workflow",
            {
                "code": code,
                "tool_ids": ["inventory/list_locations", "inventory/read_stock"],
            },
        )
        assert reply["success"]
        return json.dumps(json.loads(reply["contentItems"][0]["text"])["result"])

    _, rows, summary = trial(agent, warehouse=True, arm="toolspan")
    assert rows[0]["upstream_calls"] == {"list_locations": 1, "read_stock": 12}
    assert summary["toolspan"]["successes"] == 1
    assert summary["toolspan"]["median_all_runs"]["total_tokens"] == 110

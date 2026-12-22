import asyncio

import pytest
from mcp.types import CallToolResult, ImageContent, ListToolsResult, TextContent, Tool

from toolspan.gateway import MAX_OUTLINE, Gateway, GatewayError, outline
from toolspan.server import build_server
from toolspan.workflow import WorkflowRunner

TOOL = "fixture/read"
OUTPUT_SCHEMA = {"type": "object", "properties": {"n": {"type": "integer"}}}


class Upstream:
    def __init__(self, response=None):
        self.response = response or CallToolResult(content=[TextContent(type="text", text="ok")])
        self.finished = 0

    async def list_tools(self, cursor=None):
        return ListToolsResult(
            tools=[
                Tool(name="read", inputSchema={"type": "object"}, outputSchema=OUTPUT_SCHEMA),
                Tool(name="plain", inputSchema={"type": "object"}),
            ]
        )

    async def call_tool(self, name, arguments):
        if arguments.get("crash"):
            raise RuntimeError("Invalid structured content: PRIVATE-VALUE")
        await asyncio.sleep(0.05)
        self.finished += 1
        return self.response


def rejection(*content):
    return Upstream(CallToolResult(content=list(content), isError=True))


async def open_gateway(upstream):
    gateway = Gateway({"fixture": upstream}, {"fixture": frozenset({"read", "plain"})})
    await gateway.discover()
    return gateway


def run(code, upstream=None):
    async def scenario():
        gateway = await open_gateway(upstream or Upstream())
        async with WorkflowRunner(gateway) as runner:
            return await runner.run(code, [TOOL])

    return asyncio.run(scenario())


@pytest.mark.parametrize(
    ("code", "message"),
    [
        ("const a = 1;\nreturn missing.value;", r"ReferenceError: .*missing.*\(line 2\)"),
        ("const a = 1;\nreturn {;", r"SyntaxError: .*\(line 2\)"),
        ('throw new Error("no check_runs field");', r"Error: no check_runs field \(line 1\)"),
        ('throw "plain text";', "plain text"),
        ("const a = await 1; return a;", "synchronous"),
        ("return (async () => 1)();", "synchronous"),
        ("return {then() {}};", "synchronous"),
        ('invokeTool("fixture/read", {});', "top-level return"),
        ("return () => 1;", "JSON"),
        ('return "x".repeat(70000);', "64 KiB"),
    ],
)
def test_guest_failures_tell_the_model_what_to_fix(code, message):
    with pytest.raises(GatewayError, match=message):
        run(code)


def test_guest_error_text_is_bounded():
    with pytest.raises(GatewayError) as caught:
        run('throw new Error("x".repeat(60000));')
    assert len(str(caught.value)) < 1000


def test_hostile_thrown_values_stay_bounded_errors():
    for code in (
        "throw {get message() { throw 1; }, get name() { throw 1; }};",
        "throw null;",
        "const e = new Error('x'); e.message = {}; e.stack = 7; throw e;",
        'return __broker("[".repeat(100000));',
    ):
        with pytest.raises(GatewayError):
            run(code)


def test_upstream_rejection_text_reaches_the_guest_labelled_and_bounded():
    reply = run(
        'return invokeTool("fixture/read", {});',
        rejection(TextContent(type="text", text="Rate limited: retry in 30s " + "x" * 5000)),
    )
    assert reply["ok"] is False
    assert reply["error"].startswith("The upstream tool rejected the request: Rate limited")
    assert len(reply["error"]) < 1100


def test_upstream_rejection_without_text_keeps_the_generic_message():
    reply = run(
        'return invokeTool("fixture/read", {});',
        rejection(ImageContent(type="image", data="", mimeType="image/png")),
    )
    assert reply == {"ok": False, "error": "The upstream tool rejected the request."}


def test_unexpected_connector_exception_is_contained_and_siblings_finish():
    upstream = Upstream()
    replies = run(
        """return invokeTools([{crash: true}, {}, {}].map((args) => (
            {tool_id: "fixture/read", arguments: args})));""",
        upstream,
    )
    assert replies[0] == {"ok": False, "error": "The upstream call failed."}
    assert [reply["ok"] for reply in replies[1:]] == [True, True]
    assert upstream.finished == 2


def test_find_tools_outlines_output_only_when_declared():
    async def scenario():
        gateway = await open_gateway(Upstream())
        assert gateway.find_tools("read")[0]["output_fields"] == "{n}"
        assert "output_fields" not in gateway.find_tools("plain")[0]

    asyncio.run(scenario())


def test_output_outline_names_fields_across_unions_references_and_lists():
    schema = {
        "$defs": {"Run": {"type": "object", "properties": {"name": {}, "conclusion": {}}}},
        "oneOf": [
            {"type": "null"},
            {
                "properties": {
                    "total": {"type": "integer"},
                    "runs": {"type": "array", "items": {"$ref": "#/$defs/Run"}},
                }
            },
            {"type": "array", "items": {"properties": {"id": {}}}},
        ],
    }
    assert outline(schema) == "{total, runs[{name, conclusion}]} | [{id}]"


def test_output_outline_survives_recursive_odd_and_huge_schemas():
    node = {"properties": {"child": {"$ref": "#/$defs/Node"}}}
    assert outline({"$defs": {"Node": node}, "$ref": "#/$defs/Node"}).startswith("{child{child")
    wide = {"properties": {"p" * 40 + str(n): {} for n in range(5000)}}
    assert len(outline(wide)) <= MAX_OUTLINE + 3
    for odd in (
        {},
        {"$ref": "https://schema.invalid/x"},
        {"$ref": "#/missing"},
        {"properties": {"a": True}},
        {"items": True},
        {"properties": []},
        {"anyOf": "x"},
    ):
        assert isinstance(outline(odd), str)


def test_run_workflow_description_states_the_contract(tmp_path):
    tools = asyncio.run(build_server(tmp_path / "unused.toml").list_tools())
    description = next(tool.description for tool in tools if tool.name == "run_workflow")
    for phrase in (
        "synchronous",
        "top-level return",
        "invokeTools",
        "ok",
        "error",
        "content[0].text",
    ):
        assert phrase in description


def test_missing_worker_dependencies_are_named(tmp_path, monkeypatch):
    (tmp_path / "run.mjs").write_text("")
    monkeypatch.setattr("toolspan.workflow.WORKER", tmp_path)
    with pytest.raises(GatewayError, match="npm ci"):
        run("return 1;")


def test_unsupported_node_is_named(tmp_path, monkeypatch):
    node = tmp_path / "node"
    node.write_text("#!/bin/sh\necho 'bad option: --permission' >&2\nexit 9\n")
    node.chmod(0o755)
    monkeypatch.setattr("toolspan.workflow.which", lambda _name: str(node))
    with pytest.raises(GatewayError, match=r"22\.13"):
        run("return 1;")

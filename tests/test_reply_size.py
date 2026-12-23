"""The model pays for every reply again on each later turn, so replies carry no padding."""

import asyncio
import json

import pytest
from mcp.types import CallToolResult, ListToolsResult, TextContent, Tool

from benchmarks.github_prs import LIST
from benchmarks.surface import open_toolspan, texts
from toolspan.gateway import outline

PAYLOAD = {"title": 'Say "hi" — café', "n": 1}


class Upstream:
    def __init__(self, reply: CallToolResult) -> None:
        self.reply = reply

    async def list_tools(self, cursor=None):
        name = LIST.split("/")[1]
        return ListToolsResult(
            tools=[Tool(name=name, description="café", inputSchema={"type": "object"})]
        )

    async def call_tool(self, name, arguments):
        return self.reply


def ask(tool: str, arguments: dict, reply: CallToolResult | None = None) -> CallToolResult:
    async def scenario():
        upstream = Upstream(reply or CallToolResult(content=[]))
        async with open_toolspan(upstream) as session:
            return await session.call_tool(tool, arguments)

    result = asyncio.run(scenario())
    assert not result.isError, texts(result)
    return result


def compact(value) -> str:
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"))


@pytest.mark.parametrize(
    ("tool", "arguments"),
    [
        ("find_tools", {"query": "pull"}),
        ("run_workflow", {"code": 'return {title: "café"};', "tool_ids": [LIST]}),
    ],
)
def test_toolspan_replies_are_compact_and_sent_once(tool, arguments):
    result = ask(tool, arguments)
    [text] = texts(result)
    assert text == compact(json.loads(text))
    assert "café" in text
    assert result.structuredContent is None


def test_invoke_tool_passes_upstream_text_through_unwrapped():
    text = json.dumps(PAYLOAD)
    reply = CallToolResult(content=[TextContent(type="text", text=text)], structuredContent=PAYLOAD)
    result = ask("invoke_tool", {"tool_id": LIST, "arguments": {}}, reply)
    assert texts(result) == [text]
    assert result.structuredContent is None


def test_invoke_tool_shows_structured_output_that_has_no_text():
    reply = CallToolResult(content=[], structuredContent=PAYLOAD)
    result = ask("invoke_tool", {"tool_id": LIST, "arguments": {}}, reply)
    assert texts(result) == [compact(PAYLOAD)]


def test_invoke_tool_keeps_structured_output_that_differs_from_the_text():
    reply = CallToolResult(
        content=[TextContent(type="text", text="Found 1 item")], structuredContent=PAYLOAD
    )
    result = ask("invoke_tool", {"tool_id": LIST, "arguments": {}}, reply)
    assert texts(result) == ["Found 1 item", compact(PAYLOAD)]


def test_outline_spells_out_a_repeated_large_object_once():
    fields = {f"long_field_name_{index}": {} for index in range(6)}
    user = {"properties": fields}
    schema = {"properties": {"user": user, "reviews": {"items": {"properties": {"user": user}}}}}
    spelled = "{" + ", ".join(fields) + "}"
    assert outline(schema) == f"{{user{spelled}, reviews[{{user{{same as above}}}}]}}"


def test_outline_spells_out_objects_that_share_a_name_but_not_fields():
    first = {f"long_field_name_{index}": {} for index in range(6)}
    second = {**first, "extra": {}}
    schema = {"oneOf": [{"properties": {"user": {"properties": f}}} for f in (first, second)]}
    assert "same as above" not in outline(schema)
    assert "extra" in outline(schema)


@pytest.mark.parametrize(
    ("mode", "failed", "report"),
    [
        ({}, False, None),
        (
            {},
            True,
            {"failures": [{"call": 1, "tool_id": LIST, "error": "The upstream call timed out."}]},
        ),
        ({"call_report": "none"}, True, None),
        (
            {"call_report": "full"},
            False,
            {"attempted": 1, "succeeded": 1, "failed": 0, "failures": []},
        ),
    ],
)
def test_workflow_report_modes(monkeypatch, mode, failed, report):
    if failed:

        async def timeout(self, name, arguments):
            raise TimeoutError

        monkeypatch.setattr(Upstream, "call_tool", timeout)
    result = ask(
        "run_workflow",
        {"code": f'invokeTool("{LIST}", {{}}); return [];', "tool_ids": [LIST], **mode},
    )
    expected = {"result": []}
    if report is not None:
        expected["call_report"] = report
    assert json.loads(texts(result)[0]) == expected

"""A failed script costs far more tokens than a long reply, so failures must be rare and clear."""

import asyncio
import json

import pytest
from mcp.types import CallToolResult, ListToolsResult, TextContent, Tool

from toolspan.gateway import Gateway, GatewayError
from toolspan.server import build_server
from toolspan.workflow import WorkflowRunner

READ = "fixture/read"
CHECKS = {"total": 2, "check_runs": [{"name": "lint"}, {"name": "unit", "conclusion": "PRIVATE"}]}


class Upstream:
    def __init__(self, text: str, structured: dict | None = None) -> None:
        self.text, self.structured = text, structured

    async def list_tools(self, cursor=None):
        return ListToolsResult(tools=[Tool(name="read", inputSchema={"type": "object"})])

    async def call_tool(self, name, arguments):
        if arguments.get("slow"):
            raise TimeoutError
        content = [TextContent(type="text", text=self.text)]
        return CallToolResult(content=content, structuredContent=self.structured)


def run(code: str, text: str = json.dumps(CHECKS), structured: dict | None = None, **options):
    async def scenario():
        upstream = Upstream(text, structured)
        gateway = Gateway({"fixture": upstream}, {"fixture": frozenset({"read"})})
        await gateway.discover()
        async with WorkflowRunner(gateway) as runner:
            return await runner.run(code, [READ], **options)

    return asyncio.run(scenario())


def failure(code: str, **options) -> str:
    with pytest.raises(GatewayError) as caught:
        run(code, **options)
    return str(caught.value)


CALL = f'const reply = invokeTool("{READ}", {{}});'


@pytest.mark.parametrize(
    ("text", "structured", "expected"),
    [
        ('{"n": 1}', None, {"n": 1}),
        ("plain words", None, "plain words"),
        ("Found 1 item", {"n": 2}, {"n": 2}),
    ],
)
def test_reply_data_is_the_parsed_output(text, structured, expected):
    assert run(f"{CALL} return reply.data;", text, structured) == expected


def test_reply_data_keeps_changes_that_the_script_makes():
    assert run(f"{CALL} reply.data.n = 5; return reply.data.n;", '{"n": 1}') == 5


def test_returning_a_whole_reply_does_not_repeat_its_data():
    assert "data" not in run(f"{CALL} return reply;")


def test_reading_data_from_a_failed_call_reports_the_real_error():
    message = failure(f'return invokeTool("{READ}", {{slow: true}}).data.check_runs;')
    assert "Error: The upstream call timed out." in message


def test_script_error_lists_field_names_without_values():
    message = failure(f"{CALL} return reply.data.runs.length;")
    assert "fixture/read: {total, check_runs[{name, conclusion}]}" in message
    assert "PRIVATE" not in message and "lint" not in message


def test_oversized_result_lists_field_names():
    message = failure(f'{CALL} return "x".repeat(70000);')
    assert "64 KiB" in message and "check_runs[{name, conclusion}]" in message


def test_field_names_in_errors_are_bounded():
    wide = json.dumps({f"field_{index}": index for index in range(5000)})
    assert len(failure(f"{CALL} return missing;", text=wide)) < 1500


def test_script_error_keeps_the_failed_calls():
    code = f"""
    const replies = invokeTools([{{}}, {{slow: true}}, {{}}].map((args) => (
      {{tool_id: "{READ}", arguments: args}})));
    throw new Error("incomplete scan");
    """
    message = failure(code)
    assert "incomplete scan" in message
    assert "1 of 3 tool calls failed" in message
    assert "call 2 (fixture/read): The upstream call timed out." in message


def test_call_report_numbers_failed_calls_across_batches():
    code = f"""
    invokeTool("{READ}", {{}});
    invokeTools([{{}}, {{slow: true}}].map((args) => ({{tool_id: "{READ}", arguments: args}})));
    return [];
    """
    [failed] = run(code, include_call_report=True)["call_report"]["failures"]
    assert failed == {"call": 3, "tool_id": READ, "error": "The upstream call timed out."}


def test_descriptions_say_when_to_use_each_tool(tmp_path):
    tools = asyncio.run(build_server(tmp_path / "unused.toml").list_tools())
    text = {tool.name: tool.description for tool in tools}
    assert "one lookup" in text["invoke_tool"] and "fields you need" in text["invoke_tool"]
    assert "several replies" in text["run_workflow"] and "data" in text["run_workflow"]


def test_workflow_description_asks_for_one_script_and_a_filtered_result(tmp_path):
    tools = asyncio.run(build_server(tmp_path / "unused.toml").list_tools())
    text = next(tool.description for tool in tools if tool.name == "run_workflow")
    assert "in one script" in text and "never whole replies" in text

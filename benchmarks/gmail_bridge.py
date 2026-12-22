"""Validate embedded Toolspan against a host-owned Gmail label callback.

The host must answer each JSON request on stdin with a projected labels payload.
This probe accepts standard label names only and prints no mailbox metadata.
"""

import asyncio
import json
import sys
from collections.abc import Awaitable, Callable

from mcp.types import CallToolResult, ListToolsResult, Tool

from toolspan.embedded import HostConnection, open_executor
from toolspan.gateway import GatewayError

LABELS = ("INBOX", "UNREAD")
TOOL_NAME = "list_labels"
TOOL_ID = f"gmail/{TOOL_NAME}"
WORKFLOW = """
const reply = invokeTool("gmail/list_labels", {label_names: ["INBOX", "UNREAD"]});
if (!reply.ok) throw new Error("Label lookup failed");
const labels = reply.result.structuredContent.labels;
return ["INBOX", "UNREAD"].every(name => labels.some(label => label.name === name));
"""


async def verify(fetch: Callable[[list[str]], Awaitable[dict]]) -> dict:
    dispatches = 0

    async def list_page(_cursor: str | None) -> ListToolsResult:
        return ListToolsResult(
            tools=[
                Tool(
                    name=TOOL_NAME,
                    description="Read Gmail system label metadata.",
                    inputSchema={
                        "type": "object",
                        "properties": {
                            "label_names": {"type": "array", "items": {"enum": list(LABELS)}}
                        },
                        "required": ["label_names"],
                        "additionalProperties": False,
                    },
                )
            ]
        )

    async def dispatch(name: str, arguments: dict) -> CallToolResult:
        nonlocal dispatches
        if name != TOOL_NAME or arguments != {"label_names": list(LABELS)}:
            raise GatewayError("Only the two benchmark system labels are in scope.")
        dispatches += 1
        payload = await fetch(list(LABELS))
        # Send only system label membership to QuickJS.
        labels = [{"name": row["name"]} for row in payload["labels"] if row.get("name") in LABELS]
        return CallToolResult(content=[], structuredContent={"labels": labels})

    async with open_executor(
        {"gmail": HostConnection(list_page, dispatch)}, {"gmail": frozenset({TOOL_NAME})}
    ) as runner:
        direct = await runner.gateway.invoke_tool(TOOL_ID, {"label_names": list(LABELS)})
        observed = {row["name"] for row in direct["structuredContent"]["labels"]}
        workflow = await runner.run(WORKFLOW, [TOOL_ID])
        if not workflow or observed != set(LABELS) or dispatches != 2:
            raise RuntimeError("The Gmail compatibility probe did not verify both paths.")
    return {"direct_verified": True, "workflow_verified": True, "connector_calls": dispatches}


async def stdio_fetch(label_names: list[str]) -> dict:
    print(json.dumps({"method": TOOL_NAME, "label_names": label_names}), flush=True)
    line = await asyncio.to_thread(sys.stdin.readline)
    return json.loads(line)


if __name__ == "__main__":
    print(json.dumps(asyncio.run(verify(stdio_fetch))), flush=True)

"""Embed Toolspan using connections owned by the calling application."""

from collections.abc import AsyncIterator, Awaitable, Callable, Mapping
from contextlib import asynccontextmanager
from dataclasses import dataclass

from mcp.types import CallToolResult, ListToolsResult

from toolspan.approval import ApprovalLog, Approver
from toolspan.gateway import Gateway, ToolConnection
from toolspan.limits import Limits
from toolspan.workflow import WorkflowRunner


@dataclass(frozen=True)
class HostConnection:
    """Use the host's policy-aware dispatcher and catalog callbacks."""

    list_page: Callable[[str | None], Awaitable[ListToolsResult]]
    dispatch: Callable[[str, dict], Awaitable[CallToolResult]]

    async def list_tools(self, cursor: str | None = None) -> ListToolsResult:
        return await self.list_page(cursor)

    async def call_tool(self, name: str, arguments: dict) -> CallToolResult:
        return await self.dispatch(name, arguments)


@asynccontextmanager
async def open_executor(
    connections: Mapping[str, ToolConnection],
    read_tools: Mapping[str, frozenset[str]],
    *,
    limits: Limits | None = None,
    ask_tools: Mapping[str, frozenset[str]] | None = None,
    approve: Approver | None = None,
    approval_log: ApprovalLog | None = None,
) -> AsyncIterator[WorkflowRunner]:
    """Borrow authorized connections and own only the worker lifetime.

    Tools in `ask_tools` run only after `approve` returns True for the exact arguments.
    The caller opens and closes `approval_log`.
    """
    ask_tools = ask_tools or {}
    if connections.keys() != read_tools.keys():
        raise ValueError("Every host connection needs an explicit read-tool allowlist.")
    if any(not name or "/" in name for name in connections):
        raise ValueError("Connector names must be nonempty and cannot contain a slash.")
    if not ask_tools.keys() <= connections.keys():
        raise ValueError("ask_tools names an unknown connection.")
    if any(tools & read_tools[name] for name, tools in ask_tools.items()):
        raise ValueError("A tool cannot be in both read_tools and ask_tools.")
    gateway = Gateway(dict(connections), dict(read_tools), limits, ask_tools, approval_log)
    await gateway.discover()
    async with WorkflowRunner(gateway, approve=approve) as runner:
        yield runner

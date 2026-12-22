"""Embed Toolspan using connections owned by the calling application."""

from collections.abc import AsyncIterator, Awaitable, Callable, Mapping
from contextlib import asynccontextmanager
from dataclasses import dataclass

from mcp.types import CallToolResult, ListToolsResult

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
) -> AsyncIterator[WorkflowRunner]:
    """Borrow authorized connections and own only the worker lifetime."""
    if connections.keys() != read_tools.keys():
        raise ValueError("Every host connection needs an explicit read-tool allowlist.")
    if any(not name or "/" in name for name in connections):
        raise ValueError("Connector names must be nonempty and cannot contain a slash.")
    gateway = Gateway(dict(connections), dict(read_tools), limits)
    await gateway.discover()
    async with WorkflowRunner(gateway) as runner:
        yield runner

"""Connect benchmarks to the tool surface that the Toolspan server ships."""

from contextlib import asynccontextmanager
from pathlib import Path

from mcp.shared.memory import create_connected_server_and_client_session

from benchmarks.github_prs import CHECK, LIST
from toolspan.gateway import Gateway
from toolspan.server import build_server

ALLOWED = frozenset({LIST.split("/")[1], CHECK.split("/")[1]})


@asynccontextmanager
async def open_toolspan(connection, *, connector="github", allowed=ALLOWED):
    """Serve one borrowed connection through the real MCP server over in-memory streams."""

    @asynccontextmanager
    async def connect(_config_path):
        gateway = Gateway({connector: connection}, {connector: allowed})
        await gateway.discover()
        yield gateway

    server = build_server(Path("unused.toml"), connect=connect)
    async with create_connected_server_and_client_session(server) as session:
        yield session


def definitions(tools) -> list[dict]:
    return [
        {
            "type": "function",
            "name": tool.name,
            "description": tool.description or "",
            "inputSchema": tool.inputSchema,
        }
        for tool in tools
    ]


def texts(result) -> list[str]:
    return [item.text for item in result.content if item.type == "text"]

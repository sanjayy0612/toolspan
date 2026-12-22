"""Local stdio gateway with operator-configured Streamable HTTP connectors."""

import argparse
import os
import re
import tomllib
from contextlib import AsyncExitStack, asynccontextmanager
from pathlib import Path
from typing import Annotated
from urllib.parse import urlsplit

import httpx
from mcp import ClientSession
from mcp.client.streamable_http import streamable_http_client
from mcp.server.fastmcp import Context, FastMCP
from mcp.server.fastmcp.exceptions import ToolError
from pydantic import Field

from toolspan.gateway import Gateway, GatewayError, rejection_message
from toolspan.limits import Limits
from toolspan.workflow import WorkflowRunner


@asynccontextmanager
async def connect_gateway(config_path: Path):
    with config_path.open("rb") as config_file:
        document = tomllib.load(config_file)
    connectors = document["connectors"]
    limits = Limits.from_config(document.get("limits", {}))
    async with AsyncExitStack() as stack:
        sessions, allowlists = {}, {}
        for name, config in connectors.items():
            if not re.fullmatch(r"[a-z][a-z0-9_-]*", name):
                raise ValueError("Invalid connector name.")
            url = urlsplit(config["url"])
            if url.scheme != "https" or not url.hostname or url.username is not None:
                raise ValueError("Connector URLs must use HTTPS and omit user credentials.")
            names = config["read_tools"]
            if not isinstance(names, list) or not all(isinstance(n, str) for n in names):
                raise ValueError("read_tools must be a list of audited upstream tool names.")
            headers = dict(config.get("headers", {}))
            if token_env := config.get("token_env"):
                headers["Authorization"] = f"Bearer {os.environ[token_env]}"
            http = await stack.enter_async_context(httpx.AsyncClient(headers=headers, timeout=20))
            read, write, _ = await stack.enter_async_context(
                streamable_http_client(config["url"], http_client=http)
            )
            sessions[name] = await stack.enter_async_context(ClientSession(read, write))
            await sessions[name].initialize()
            allowlists[name] = frozenset(names)
        gateway = Gateway(sessions, allowlists, limits)
        await gateway.discover()
        yield gateway


def build_server(config_path: Path) -> FastMCP:
    @asynccontextmanager
    async def lifespan(_server):
        async with connect_gateway(config_path) as gateway, WorkflowRunner(gateway) as runner:
            yield gateway, runner

    server = FastMCP("Toolspan", lifespan=lifespan)

    @server.tool()
    def find_tools(
        query: Annotated[str, Field(min_length=1, max_length=256)],
        ctx: Context,
        limit: Annotated[int, Field(ge=1, le=10)] = 5,
    ) -> list[dict]:
        """Search the configured tool catalog and return matching tool IDs and declared schemas."""
        return ctx.request_context.lifespan_context[0].find_tools(query, limit)

    @server.tool()
    async def invoke_tool(tool_id: str, arguments: dict, ctx: Context) -> dict:
        """Call an authorized upstream tool by the exact ID returned by find_tools."""
        try:
            result = await ctx.request_context.lifespan_context[0].invoke_tool(tool_id, arguments)
        except GatewayError as exc:
            raise ToolError(str(exc)) from None
        if result.get("isError"):
            raise ToolError(rejection_message(result))
        return result

    @server.tool()
    async def run_workflow(
        code: Annotated[str, Field(min_length=1, max_length=16384)],
        tool_ids: Annotated[list[str], Field(min_length=1, max_length=16)],
        ctx: Context,
    ) -> dict:
        """Run a synchronous JavaScript function body that calls tools and returns JSON.

        Finish with a top-level return. Do not use async, await, or a wrapper function.
        List every tool the code calls in tool_ids, using exact IDs from find_tools.
        Call one tool with invokeTool(toolId, args), or run calls in parallel with
        invokeTools([{tool_id, arguments}]). Each reply is {ok: true, result} or
        {ok: false, error}. Check ok first. Tool output is usually JSON text in
        result.content[0].text. All tools must share one connector.
        """
        try:
            result = await ctx.request_context.lifespan_context[1].run(code, tool_ids)
        except GatewayError as exc:
            raise ToolError(str(exc)) from None
        return {"result": result}

    return server


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--config", type=Path, default=Path("toolspan.toml"))
    build_server(parser.parse_args().config).run(transport="stdio")

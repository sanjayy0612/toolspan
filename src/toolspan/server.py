"""Local stdio gateway with operator-configured Streamable HTTP connectors."""

import argparse
import asyncio
import json
import logging
import re
import tomllib
from contextlib import asynccontextmanager, closing, nullcontext
from pathlib import Path
from typing import Annotated, Literal
from urllib.parse import urlsplit
from urllib.request import url2pathname

from mcp.server.fastmcp import Context, FastMCP
from mcp.server.fastmcp.exceptions import ToolError
from mcp.types import (
    CallToolResult,
    ClientCapabilities,
    ElicitationCapability,
    RootsCapability,
    TextContent,
)
from pydantic import Field

from toolspan.approval import ApprovalLog, Approver, SessionLog, describe
from toolspan.connectors import ConnectorConfig, open_connectors
from toolspan.gateway import GatewayError, rejection_message
from toolspan.limits import Limits
from toolspan.workflow import WorkflowRunner

logger = logging.getLogger(__name__)
APPROVAL_LOGS = ".toolspan/approvals"  # Inside the home folder, so no project can commit it.


def load_connectors(config_path: Path) -> list[ConnectorConfig]:
    """Read the connector configuration and reject mistakes before anything connects."""
    with config_path.open("rb") as config_file:
        connectors = tomllib.load(config_file)["connectors"]
    configs = []
    for name, config in connectors.items():
        if not re.fullmatch(r"[a-z][a-z0-9_-]*", name):
            raise ValueError("Invalid connector name.")
        url = urlsplit(config["url"])
        if url.scheme != "https" or not url.hostname or url.username is not None:
            raise ValueError("Connector URLs must use HTTPS and omit user credentials.")
        if url.port == 0:  # Reading the port also rejects a malformed one.
            raise ValueError("Connector URLs must use a valid port.")
        names = config["read_tools"]
        if not isinstance(names, list) or not all(isinstance(n, str) for n in names):
            raise ValueError("read_tools must be a list of audited upstream tool names.")
        actions = config.get("ask_tools", [])
        if not isinstance(actions, list) or not all(isinstance(n, str) for n in actions):
            raise ValueError("ask_tools must be a list of upstream tool names.")
        if set(names) & set(actions):
            raise ValueError("A tool cannot be in both read_tools and ask_tools.")
        if "approval_log" in config:  # TOML puts a key written below a table inside that table.
            raise ValueError("approval_log must come before the first [table].")
        token_env = config.get("token_env")
        if token_env is not None and not isinstance(token_env, str):
            raise ValueError("token_env must name an environment variable.")
        headers = config.get("headers", {})
        if not isinstance(headers, dict) or not all(isinstance(v, str) for v in headers.values()):
            raise ValueError("headers must be a table of strings.")
        configs.append(
            ConnectorConfig(
                name, config["url"], frozenset(names), frozenset(actions), headers, token_env
            )
        )
    return configs


def load_limits(config_path: Path) -> Limits:
    with config_path.open("rb") as config_file:
        return Limits.from_config(tomllib.load(config_file).get("limits", {}))


def load_approval_log(config_path: Path) -> SessionLog | None:
    with config_path.open("rb") as config_file:
        enabled = tomllib.load(config_file).get("approval_log", False)
    if not isinstance(enabled, bool):
        raise ValueError("approval_log must be true or false.")  # noqa: TRY004
    return SessionLog(Path.home() / APPROVAL_LOGS) if enabled else None


@asynccontextmanager
async def connect_gateway(config_path: Path):
    limits = load_limits(config_path)
    connectors = load_connectors(config_path)
    approval_log = load_approval_log(config_path)
    with closing(approval_log) if approval_log else nullcontext() as log:
        async with open_connectors(connectors, limits, log) as gateway:
            yield gateway


def quiet_sdk_logs() -> None:
    """Keep URLs, session IDs and response data out of stderr. Connectors log their own failures."""
    for name in ("httpx", "httpcore", "mcp.client", "client"):
        logging.getLogger(name).setLevel(logging.CRITICAL)
    # The SDK's shared session logs whole messages directly on the root logger.
    logging.getLogger().addFilter(
        lambda record: not Path(record.pathname).match("mcp/shared/session.py")
    )


# Written by hand because Codex silently cancels forms with extra keys, such as Pydantic's title.
APPROVAL_FORM = {
    "type": "object",
    "properties": {
        "approve": {"type": "boolean", "description": "Allow this exact action to run once."}
    },
    "required": ["approve"],
}


def approver(ctx: Context) -> Approver | None:
    """Ask through the host's own prompt, or return None if the host has none."""
    needed = ClientCapabilities(elicitation=ElicitationCapability())
    if not ctx.session.check_client_capability(needed):
        return None

    async def approve(tool_id: str, arguments: dict) -> bool:
        answer = await ctx.session.elicit_form(
            describe(tool_id, arguments), APPROVAL_FORM, related_request_id=ctx.request_id
        )
        if answer.action == "cancel":
            raise GatewayError(
                "The approval request was closed without an answer. The call was not run."
            )
        return answer.action == "accept" and (answer.content or {}).get("approve") is True

    return approve


async def identify(ctx: Context, log: ApprovalLog | None) -> None:
    """Tell the session's log which project and host it belongs to, once."""
    if not isinstance(log, SessionLog) or log.project is not None:
        return
    # Hosts without roots, such as Codex, start the gateway in the project folder.
    project = Path.cwd()
    if ctx.session.check_client_capability(ClientCapabilities(roots=RootsCapability())):
        try:
            async with asyncio.timeout(5):
                roots = (await ctx.session.list_roots()).roots
            if roots:
                project = Path(url2pathname(urlsplit(str(roots[0].uri)).path))
        except Exception as exc:  # noqa: BLE001
            logger.warning("The host did not name its project: %s", type(exc).__name__)
    if params := ctx.session.client_params:
        log.host = params.clientInfo.name
    log.project = project


def compact(value: object) -> TextContent:
    """Encode without padding. The model pays for a reply again on every later turn."""
    text = json.dumps(value, ensure_ascii=False, separators=(",", ":"))
    return TextContent(type="text", text=text)


def direct_reply(result: dict) -> CallToolResult:
    """Pass upstream content through, adding structured output only if no text repeats it."""
    reply = CallToolResult.model_validate(result)
    data, reply.structuredContent = reply.structuredContent, None
    if data is None:
        return reply
    for item in reply.content:
        try:
            if item.type == "text" and json.loads(item.text) == data:
                return reply
        except (ValueError, RecursionError):
            continue
    reply.content.append(compact(data))
    return reply


def build_server(config_path: Path, *, connect=connect_gateway) -> FastMCP:
    @asynccontextmanager
    async def lifespan(_server):
        async with connect(config_path) as gateway, WorkflowRunner(gateway) as runner:
            yield gateway, runner

    server = FastMCP("Toolspan", lifespan=lifespan)

    @server.tool()
    async def find_tools(
        query: Annotated[str, Field(min_length=1, max_length=256)],
        ctx: Context,
        limit: Annotated[int, Field(ge=1, le=10)] = 5,
    ) -> CallToolResult:
        """Search the configured tool catalog and return matching tool IDs and input schemas.

        output_fields, when present, outlines the fields of the tool's JSON output.
        needs_approval means a person must approve each call. Calls wait for their answer.

        An entry with a connector and an error means that connector's tools cannot be used now,
        so tools may be missing from the results.
        """
        found = await ctx.request_context.lifespan_context[0].search_tools(query, limit)
        return CallToolResult(content=[compact(entry) for entry in found])

    @server.tool()
    async def invoke_tool(tool_id: str, arguments: dict, ctx: Context) -> CallToolResult:
        """Call an authorized upstream tool by the exact ID returned by find_tools.

        Best for one lookup. Request only the fields you need if the tool lets you choose.
        """
        try:
            gateway = ctx.request_context.lifespan_context[0]
            await identify(ctx, gateway.approval_log)
            result = await gateway.invoke_tool(tool_id, arguments, approve=approver(ctx))
        except GatewayError as exc:
            raise ToolError(str(exc)) from None
        if result.get("isError"):
            raise ToolError(rejection_message(result))
        return direct_reply(result)

    @server.tool()
    async def run_workflow(
        code: Annotated[str, Field(min_length=1, max_length=16384)],
        tool_ids: Annotated[list[str], Field(min_length=1, max_length=16)],
        ctx: Context,
        call_report: Literal["failures", "full", "none"] = "failures",
    ) -> CallToolResult:
        """Run a synchronous JavaScript function body that calls tools and returns JSON.

        Use it to filter or combine several replies. List and read items in one script.
        Return only what the answer needs, never whole replies. output_fields from
        find_tools names the fields in data. Finish with a top-level return.
        Do not use async, await, or a wrapper function.
        List every tool the code calls in tool_ids, using exact IDs from find_tools.
        Call one tool with invokeTool(toolId, args), or run calls in parallel with
        invokeTools([{tool_id, arguments}]). Each reply is {ok: true, data} or
        {ok: false, error}. Check ok first. data is the tool's output, already parsed
        if it is JSON. All tools must share one connector.
        call_report defaults to failures only. Use full for counts or none to omit it.
        A call that needs approval pauses the code until a person answers, then continues.
        """
        try:
            gateway, runner = ctx.request_context.lifespan_context
            await identify(ctx, gateway.approval_log)
            response = await runner.run(
                code, tool_ids, approve=approver(ctx), include_call_report=call_report != "none"
            )
            if call_report == "none":
                response = {"result": response}
            elif call_report == "failures":
                failures = response.pop("call_report")["failures"]
                if failures:
                    response["call_report"] = {"failures": failures}
            return CallToolResult(content=[compact(response)])
        except GatewayError as exc:
            raise ToolError(str(exc)) from None

    return server


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--config", type=Path, default=Path("toolspan.toml"))
    server = build_server(parser.parse_args().config)
    quiet_sdk_logs()
    server.run(transport="stdio")

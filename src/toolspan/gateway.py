"""Read-only MCP discovery and invocation through an operator allowlist."""

import asyncio
import json
import logging
import re
from collections.abc import Iterable, Mapping
from typing import Protocol

from jsonschema import validators
from jsonschema.exceptions import SchemaError
from mcp.types import CallToolResult, ListToolsResult, Tool
from referencing import Registry
from referencing.exceptions import Unresolvable

from toolspan.limits import Limits

logger = logging.getLogger(__name__)
MAX_REJECTION = 1000
CALL_TIMEOUT = 20
MAX_OUTLINE = 2000
OUTLINE_DEPTH = 4
OUTLINE_NODES = 1000  # Bounds the work on wide recursive schemas.


class ToolConnection(Protocol):
    async def list_tools(self, cursor: str | None = None) -> ListToolsResult: ...
    async def call_tool(self, name: str, arguments: dict) -> CallToolResult: ...


class GatewayError(Exception):
    """A bounded error suitable for display to the MCP host."""


def rejection_message(result: dict) -> str:
    """Label and bound the untrusted text of an upstream tool error."""
    parts = [item["text"] for item in result.get("content", []) if item.get("type") == "text"]
    text = "\n".join(parts).strip()
    if not text:
        return "The upstream tool rejected the request."
    if len(text) > MAX_REJECTION:
        text = text[:MAX_REJECTION] + "..."
    return f"The upstream tool rejected the request: {text}"


def outline(schema: dict) -> str:
    """List an output schema's field names. Full schemas can cost thousands of tokens."""

    visited = 0

    def walk(node: object, depth: int) -> str:
        nonlocal visited
        visited += 1
        if not isinstance(node, dict) or depth > OUTLINE_DEPTH or visited > OUTLINE_NODES:
            return ""
        if isinstance(ref := node.get("$ref"), str):
            if not ref.startswith("#/"):
                return ""
            target = schema
            for key in ref[2:].split("/"):
                target = target.get(key) if isinstance(target, dict) else None
            return walk(target, depth + 1)
        for union in ("oneOf", "anyOf", "allOf"):
            if isinstance(node.get(union), list):
                options = dict.fromkeys(walk(option, depth) for option in node[union])
                return " | ".join(option for option in options if option)
        if isinstance(fields := node.get("properties"), dict):
            names = (name + walk(field, depth + 1) for name, field in fields.items())
            return "{" + ", ".join(names) + "}"
        if "items" in node:
            return f"[{walk(node['items'], depth + 1)}]"
        return ""

    text = walk(schema, 0)
    return text if len(text) <= MAX_OUTLINE else text[:MAX_OUTLINE] + "..."


class Gateway:
    def __init__(
        self,
        sessions: Mapping[str, ToolConnection],
        allowlists: Mapping[str, frozenset[str]],
        limits: Limits | None = None,
    ) -> None:
        self.sessions = sessions
        self.allowlists = allowlists
        self.limits = limits or Limits()
        self.catalog: dict[str, Tool] = {}
        self.slots = {name: asyncio.Semaphore(4) for name in sessions}

    async def discover(self) -> None:
        catalog = {}
        for connector, session in self.sessions.items():
            async with asyncio.timeout(20):
                catalog |= await self._load(connector, session)
        self.catalog = catalog

    async def refresh(self, connector: str, session: ToolConnection) -> None:
        """Replace one connector's tools, or leave the catalog untouched on failure."""
        fresh = await self._load(connector, session)
        prefix = f"{connector}/"
        others = {key: tool for key, tool in self.catalog.items() if not key.startswith(prefix)}
        self.catalog = others | fresh

    async def _load(self, connector: str, session: ToolConnection) -> dict[str, Tool]:
        catalog = {}
        cursor = None
        seen = set()
        while True:
            page = await session.list_tools(cursor=cursor)
            for tool in page.tools:
                if tool.name in self.allowlists[connector]:
                    catalog[f"{connector}/{tool.name}"] = tool
            cursor = page.nextCursor
            if cursor is None:
                return catalog
            if cursor in seen:
                raise GatewayError("Upstream returned a repeated catalog cursor.")
            seen.add(cursor)

    async def prepare(self, tool_ids: Iterable[str]) -> None:
        """Raise if a connector is unusable. Hosts own their connections, so assume they work."""

    async def search_tools(self, query: str, limit: int = 5) -> list[dict]:
        """Search for the model. Gateways with supervised connectors also report problems."""
        return self.find_tools(query, limit)

    def find_tools(self, query: str, limit: int = 5) -> list[dict]:
        terms = set(re.findall(r"[^\W_]+", query.casefold()))
        if not terms:
            return []
        matches = []
        for tool_id, tool in self.catalog.items():
            name = set(re.findall(r"[^\W_]+", tool_id.casefold()))
            description = set(re.findall(r"[^\W_]+", (tool.description or "").casefold()))
            score = 3 * len(terms & name) + len(terms & description)
            if score:
                matches.append((-score, tool_id, tool))
        return [
            {
                "id": tool_id,
                "description": (tool.description or "")[:1500],
                "input_schema": tool.inputSchema,
                **({"output_fields": fields} if fields else {}),
            }
            for _, tool_id, tool in sorted(matches)[:limit]
            for fields in [outline(tool.outputSchema or {})]
        ]

    async def invoke_tool(
        self, tool_id: str, arguments: dict, *, max_result_bytes: int | None = None
    ) -> dict:
        """Call one allowlisted tool. The result limit defaults to what the model may receive."""
        if max_result_bytes is None:
            max_result_bytes = self.limits.result_bytes
        tool = self.catalog.get(tool_id)
        if tool is None:
            raise GatewayError("Tool is unavailable or outside the configured allowlist.")
        connector, _ = tool_id.split("/", 1)
        schema = tool.inputSchema
        validator_cls = validators.validator_for(schema)
        try:
            validator_cls.check_schema(schema)
            # Disable remote reference retrieval. Local references remain available.
            validator = validator_cls(schema, registry=Registry())
            if not validator.is_valid(arguments):
                raise GatewayError("Arguments do not match the tool input schema.")
        except SchemaError:
            raise GatewayError("The tool input schema is invalid.") from None
        except Unresolvable:
            raise GatewayError("The tool input schema could not be resolved.") from None

        try:
            async with asyncio.timeout(CALL_TIMEOUT), self.slots[connector]:
                result = await self.sessions[connector].call_tool(tool.name, arguments)
        except TimeoutError:
            raise GatewayError("The upstream call timed out.") from None
        except GatewayError:
            raise
        except Exception as exc:  # noqa: BLE001
            # SDK and host exceptions can carry response data or endpoints. Log only the type.
            logger.warning("Upstream call to %s failed: %s", tool_id, type(exc).__name__)
            raise GatewayError("The upstream call failed.") from None

        payload = result.model_dump(mode="json", by_alias=True, exclude_none=True)
        if len(json.dumps(payload).encode()) > max_result_bytes:
            raise GatewayError("The upstream result exceeds the configured size limit.")
        return payload

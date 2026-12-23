"""Deterministic warehouse fixture for comparing model tool surfaces."""

import json

from mcp.types import CallToolResult, ListToolsResult, TextContent, Tool

LOCATIONS = tuple(f"W{i:02}" for i in range(1, 13))
ALLOWED = frozenset({"list_locations", "read_stock"})
PROMPT = (
    "Find each item below its reorder level across all warehouses. "
    "Return shortfalls with location, sku, and available quantity."
)
FIELDS = {
    "location": {"type": "string"},
    "sku": {"type": "string"},
    "available": {"type": "integer"},
}
SCHEMA = {
    "type": "object",
    "properties": {
        "shortfalls": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": FIELDS,
                "required": list(FIELDS),
                "additionalProperties": False,
            },
        }
    },
    "required": ["shortfalls"],
    "additionalProperties": False,
}
EXPECTED = [{"location": f"W{i:02}", "sku": f"SKU{i * 3:04}", "available": 4} for i in (4, 8, 12)]


def score(answer, expected):
    try:
        return sorted(json.loads(answer)["shortfalls"], key=lambda row: row["location"]) == expected
    except (KeyError, TypeError, ValueError):
        return False


class Inventory:
    async def list_tools(self, cursor=None):
        return ListToolsResult(
            tools=[
                Tool(
                    name=name,
                    description=description,
                    inputSchema={
                        "type": "object",
                        "properties": fields,
                        "required": list(fields),
                        "additionalProperties": False,
                    },
                )
                for name, description, fields in (
                    ("list_locations", "List warehouse locations.", {}),
                    (
                        "read_stock",
                        "Read inventory and reorder levels for a warehouse.",
                        {"location": {"type": "string", "enum": list(LOCATIONS)}},
                    ),
                )
            ]
        )

    async def call_tool(self, name, arguments):
        if name == "list_locations":
            payload = {"locations": LOCATIONS}
        else:
            location = arguments.get("location")
            if name != "read_stock" or location not in LOCATIONS:
                return CallToolResult(
                    isError=True,
                    content=[TextContent(type="text", text="Unknown inventory tool or location.")],
                )
            index = LOCATIONS.index(location) + 1
            payload = {
                "items": [
                    {
                        "sku": f"SKU{j:04}",
                        "available": 4 if index % 4 == 0 and j == index * 3 else 40 + j,
                        "reorder_at": 10,
                        "description": f"Replacement assembly {j} for warehouse operations",
                        "bin": f"{location}-A{j:02}",
                        "supplier": "Example Industrial Supply",
                    }
                    for j in range(1, 45)
                ]
            }
        return CallToolResult(
            content=[TextContent(type="text", text=json.dumps(payload, separators=(",", ":")))]
        )

"""Ask a person before running a tool that takes a real action."""

import json
from collections.abc import Awaitable, Callable

# Receives the tool ID and the exact arguments. Only True lets the call run.
Approver = Callable[[str, dict], Awaitable[bool]]
MAX_REVIEW = 4000


def describe(tool_id: str, arguments: dict) -> str | None:
    """Show the exact call, or return None when it is too long for a person to review."""
    # ASCII escapes expose invisible and direction-changing characters.
    shown = json.dumps(arguments, indent=2)
    if len(shown) > MAX_REVIEW:
        return None
    return f"Allow this action?\n\nTool: {tool_id}\nArguments: {shown}"

"""Ask a person before running a tool that takes a real action."""

import hashlib
import json
import os
import re
import uuid
from collections.abc import Awaitable, Callable
from datetime import UTC, datetime
from pathlib import Path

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


class ApprovalLog:
    """Append one JSON line per event, so a person can check later what was asked and what ran.

    Arguments are recorded as shown to the person, so only the owner can read a new file.
    """

    def __init__(self, path: Path) -> None:
        self._file = os.open(path, os.O_WRONLY | os.O_APPEND | os.O_CREAT, 0o600)

    def close(self) -> None:
        os.close(self._file)

    def write(self, request: str, event: str, **details: object) -> None:
        """Raise OSError unless the whole line was written."""
        time = datetime.now(UTC).isoformat(timespec="milliseconds")
        entry = {"time": time, "request": request, "event": event, **details}
        line = json.dumps(entry).encode() + b"\n"
        # One append per line keeps entries whole when several gateways share the file.
        if os.write(self._file, line) != len(line):
            raise OSError("The approval log entry was cut short.")

    def start(self, tool_id: str, arguments: dict) -> str:
        request = uuid.uuid4().hex
        shown = describe(tool_id, arguments) is not None
        details = {"arguments": arguments} if shown else {"arguments_omitted": "too long"}
        self.write(request, "asked", tool=tool_id, **details)
        return request


class SessionLog(ApprovalLog):
    """Keep one file per agent session, in a folder for the project the agent works in.

    The file is created by the first approval request, so other sessions leave nothing behind.
    """

    def __init__(self, root: Path) -> None:
        # Fail at startup rather than at the first action.
        root.mkdir(mode=0o700, parents=True, exist_ok=True)
        self.root = root
        self.project: Path | None = None
        self.host = ""
        self._file = None

    def close(self) -> None:
        if self._file is not None:
            super().close()
            self._file = None

    def start(self, tool_id: str, arguments: dict) -> str:
        if self._file is None:
            self._open()
        return super().start(tool_id, arguments)

    def _open(self) -> None:
        project = self.project or Path.cwd()
        name = re.sub(r"[^\w.-]+", "_", project.name)[:60].strip(".") or "project"
        # The suffix separates projects whose folders share a name.
        suffix = hashlib.sha256(os.fsencode(project)).hexdigest()[:8]
        folder = self.root / f"{name}-{suffix}"
        folder.mkdir(mode=0o700, exist_ok=True)
        session = uuid.uuid4().hex
        started = datetime.now(UTC).strftime("%Y-%m-%dT%H-%M-%SZ")
        super().__init__(folder / f"{started}-{session[:8]}.jsonl")
        try:
            self.write(session, "session", project=str(project), host=self.host)
        except OSError:
            self.close()
            raise

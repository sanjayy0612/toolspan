"""Serve a fake GitHub through Toolspan. Reads run freely. Merging needs a person's approval.

Every call that reaches the fake GitHub is appended to the journal file, so you can check that
nothing ran before approval and nothing ran twice.
"""

import argparse
from contextlib import asynccontextmanager
from pathlib import Path

from mcp.server.fastmcp import FastMCP
from mcp.shared.memory import create_connected_server_and_client_session

from toolspan.approval import ApprovalLog, SessionLog
from toolspan.gateway import Gateway
from toolspan.limits import Limits
from toolspan.server import APPROVAL_LOGS, build_server

READ_TOOLS = frozenset({"list_pull_requests", "get_checks"})
ASK_TOOLS = frozenset({"merge_pull_request"})
PULLS = {101: "failure", 102: "success", 103: "failure", 104: "pending", 105: "failure"}


def fake_github(journal: Path) -> FastMCP:
    server = FastMCP("Fake GitHub", log_level="CRITICAL")

    def record(line: str) -> None:
        with journal.open("a") as file:
            file.write(line + "\n")

    @server.tool()
    def list_pull_requests() -> dict:
        """List the open pull requests."""
        record("list")
        return {"pull_requests": [{"number": n, "title": f"Change {n}"} for n in PULLS]}

    @server.tool()
    def get_checks(number: int) -> dict:
        """Get the CI conclusion for one pull request."""
        record(f"checks {number}")
        return {"number": number, "conclusion": PULLS[number]}

    @server.tool()
    def merge_pull_request(number: int) -> dict:
        """Merge one pull request."""
        record(f"MERGE {number}")
        return {"number": number, "merged": True}

    return server


def demo_server(
    journal: Path, limits: Limits | None = None, approval_log: ApprovalLog | None = None
) -> FastMCP:
    @asynccontextmanager
    async def connect(_config_path):
        async with create_connected_server_and_client_session(fake_github(journal)) as session:
            gateway = Gateway(
                {"github": session},
                {"github": READ_TOOLS},
                limits,
                {"github": ASK_TOOLS},
                approval_log,
            )
            await gateway.discover()
            yield gateway

    return build_server(Path("unused.toml"), connect=connect)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--journal", type=Path, required=True)
    parser.add_argument("--approval-log", action="store_true")
    options = parser.parse_args()
    log = SessionLog(Path.home() / APPROVAL_LOGS) if options.approval_log else None
    demo_server(options.journal, approval_log=log).run(transport="stdio")

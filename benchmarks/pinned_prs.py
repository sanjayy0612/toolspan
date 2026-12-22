"""Serve a pinned GitHub PR upstream with a known answer and no network access.

Tool definitions are the GitHub MCP server's own snapshots. Pull requests and checks are
synthetic, shaped like that server's output and sized like its public repository's PRs.
"""

import hashlib
import json
from pathlib import Path

from jsonschema import Draft202012Validator
from mcp.types import CallToolResult, ListToolsResult, TextContent, Tool

OWNER, REPO = "example-org", "storefront"
QUERY = {"owner": OWNER, "repo": REPO, "state": "open", "perPage": 4}
EXPECTED = [
    {
        "number": 2318,
        "failing_checks": ["integration (postgres)", "license-scan", "unit (windows-latest)"],
    },
    {"number": 2311, "failing_checks": ["deploy-preview", "lint"]},
]
TOOLS = json.loads(Path(__file__).with_name("fixtures").joinpath("github_tools.json").read_text())

# Conclusions that differ from success. None marks a check that has not finished.
PULLS = {
    2318: {
        "title": "Reserve inventory while a payment is pending",
        "checks": {
            "unit (windows-latest)": "failure",
            "integration (postgres)": "timed_out",
            "license-scan": "startup_failure",
            "coverage": "neutral",
        },
    },
    2315: {
        "title": "Cache category pages at the edge",
        "checks": {"docs-preview": "skipped", "coverage": "neutral"},
    },
    2311: {
        "title": "Move checkout totals into a pricing service",
        "checks": {
            "lint": "failure",
            "deploy-preview": "action_required",
            "e2e (chromium)": "cancelled",
        },
    },
    2307: {
        "title": "Upgrade the search client",
        "checks": {"e2e (chromium)": "cancelled", "docs-preview": "skipped", "bundle-size": None},
    },
    2309: {
        "title": "Remove the legacy coupon endpoint",
        "state": "closed",
        "checks": {"build (macos-latest)": "failure"},
    },
    # Open and failing, but older than the four PRs that the task asks about.
    2302: {"title": "Retry webhook deliveries", "checks": {"codeql (go)": "failure"}},
    2296: {"title": "Document the returns flow", "checks": {}},
}
CHECKS = (
    *(f"build ({system}-latest)" for system in ("ubuntu", "windows", "macos")),
    *(f"unit ({system}-latest)" for system in ("ubuntu", "windows", "macos")),
    *(f"integration ({store})" for store in ("postgres", "redis", "kafka")),
    *(f"e2e ({browser})" for browser in ("chromium", "firefox", "webkit")),
    *(f"codeql ({language})" for language in ("go", "javascript", "actions")),
    *("lint", "format", "typecheck", "coverage", "bundle-size", "license-scan"),
    *("dependency-review", "docs-check", "docs-preview", "deploy-preview", "conventional-title"),
)
SENTENCES = (
    "The previous behaviour depended on request ordering, which broke when two workers raced.",
    "This keeps the public response shape unchanged and only moves where the value is computed.",
    "Reviewers should start with the service layer because the handlers are mostly mechanical.",
    "The migration is additive, so the old and new versions can run side by side during rollout.",
    "I compared traces from staging before and after the change and saw no new slow queries.",
    "Existing callers that omit the new option continue to receive the old default.",
    "A feature flag guards the new path and can be turned off without a deploy.",
    "The retry budget is shared across attempts so a slow dependency cannot extend the request.",
    "Follow-up work will delete the compatibility shim after one full release cycle.",
    "Errors now carry the order reference, which support asked for in the last incident review.",
)


def digest(*parts) -> str:
    return hashlib.sha1("/".join(map(str, parts)).encode()).hexdigest()


def pick(limit: int, *parts) -> int:
    return int(digest(*parts), 16) % limit


def body(number: int) -> str:
    sections = []
    for heading in ("Summary", "Why", "What changed", "Rollout", "Testing"):
        lines = [
            SENTENCES[(pick(len(SENTENCES), number, heading) + 3 * index) % len(SENTENCES)]
            for index in range(2 + pick(6, number, heading, "length"))
        ]
        bullet = "- " if heading in ("What changed", "Testing") else ""
        sections.append(f"## {heading}\n\n" + "\n".join(bullet + line for line in lines))
    return "\n\n".join(sections) + f"\n\nCloses #{number - 40}"


def pull_request(number: int) -> dict:
    login = ("mira-chen", "tobias-k", "dependabot[bot]")[number % 3]
    created = f"2026-03-{number - 2290:02}T09:15:00Z"
    repo = {"full_name": f"{OWNER}/{REPO}", "description": "Example storefront and checkout API"}
    return {
        "number": number,
        "title": PULLS[number]["title"],
        "body": body(number),
        "state": PULLS[number].get("state", "open"),
        "draft": False,
        "merged": False,
        "html_url": f"https://github.com/{OWNER}/{REPO}/pull/{number}",
        "user": {
            "login": login,
            "id": pick(10**8, login),
            "profile_url": f"https://github.com/{login}",
            "avatar_url": f"https://avatars.githubusercontent.com/u/{pick(10**8, login)}?v=4",
        },
        "labels": ["checkout", "needs-review"],
        "head": {"ref": f"change/{number}", "sha": digest(number, "head"), "repo": repo},
        "base": {"ref": "main", "sha": digest("main"), "repo": repo},
        "created_at": created,
        "updated_at": created.replace("09:15", f"{10 + pick(12, number)}:40"),
    }


def check_runs(number: int) -> list[dict]:
    runs = []
    overrides = PULLS[number]["checks"]
    for name in CHECKS:
        # Drop a few passing checks so that PRs do not share one check list.
        if name not in overrides and pick(8, number, name) == 0:
            continue
        run_id = 60_000_000_000 + pick(10**9, number, name)
        url = f"https://github.com/{OWNER}/{REPO}/actions/runs/{run_id // 7}/job/{run_id}"
        conclusion = overrides.get(name, "success")
        done = {"conclusion": conclusion} if conclusion else {}
        runs.append(
            {
                "id": run_id,
                "name": name,
                "status": "completed" if conclusion else "in_progress",
                **done,
                "html_url": url,
                "details_url": url,
                "started_at": f"2026-03-{number - 2290:02}T09:16:00Z",
                **({"completed_at": f"2026-03-{number - 2290:02}T09:24:00Z"} if done else {}),
            }
        )
    return runs


def paged(items: list, arguments: dict) -> list:
    size, page = int(arguments.get("perPage", 30)), int(arguments.get("page", 1))
    return items[(page - 1) * size : page * size]


class PinnedUpstream:
    """Answer the two PR tools the way the GitHub MCP server does."""

    def __init__(self, only=PULLS) -> None:
        self.numbers = sorted(only, reverse=True)
        self.tools = {tool["name"]: tool for tool in TOOLS["tools"]}

    async def list_tools(self, cursor=None) -> ListToolsResult:
        return ListToolsResult(tools=[Tool.model_validate(tool) for tool in self.tools.values()])

    async def call_tool(self, name: str, arguments: dict) -> CallToolResult:
        try:
            payload = self.answer(name, arguments)
        except ValueError as exc:
            return CallToolResult(content=[TextContent(type="text", text=str(exc))], isError=True)
        text = json.dumps(payload, separators=(",", ":"))
        return CallToolResult(
            content=[TextContent(type="text", text=text)],
            # Only the tool with a declared output schema also returns structured content.
            structuredContent=payload if "outputSchema" in self.tools[name] else None,
        )

    def answer(self, name: str, arguments: dict) -> list | dict:
        for error in Draft202012Validator(self.tools[name]["inputSchema"]).iter_errors(arguments):
            raise ValueError(f"invalid arguments: {error.message}")
        if (arguments["owner"], arguments["repo"]) != (OWNER, REPO):
            raise ValueError(f"{name} failed: 404 Not Found")
        if name == "list_pull_requests":
            return self.list_pull_requests(arguments)
        number, method = arguments["pullNumber"], arguments["method"]
        if number not in self.numbers:
            raise ValueError("failed to get pull request: 404 Not Found")
        if method == "get":
            return {**pull_request(number), "auto_merge": None}
        if method == "get_check_runs":
            runs = check_runs(number)
            return {"total_count": len(runs), "check_runs": paged(runs, arguments)}
        if method == "get_status":
            sha = digest(number, "head")
            return {"state": "pending", "sha": sha, "total_count": 0, "statuses": []}
        raise ValueError(f"The pinned fixture has no recorded data for {method}.")

    def list_pull_requests(self, arguments: dict) -> list[dict]:
        pulls = [pull_request(number) for number in self.numbers]
        state = arguments.get("state", "open")
        pulls = [pull for pull in pulls if state in ("all", pull["state"])]
        for side in ("head", "base"):
            if ref := arguments.get(side):
                pulls = [pull for pull in pulls if pull[side]["ref"] == ref.split(":")[-1]]
        sort = arguments.get("sort", "created")
        key = "updated_at" if sort == "updated" else "created_at"
        direction = arguments.get("direction", "desc" if sort == "created" else "asc")
        pulls.sort(key=lambda pull: pull[key], reverse=direction == "desc")
        pulls = paged(pulls, arguments)
        if fields := arguments.get("fields"):
            pulls = [{k: v for k, v in pull.items() if k in fields} for pull in pulls]
        return pulls

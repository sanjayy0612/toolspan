# <img src="docs/brand/toolspan-icon.png" alt="" width="40" height="40"> Toolspan

A self-hosted Python gateway for existing MCP tools with direct calls and
sandboxed JavaScript workflows.

## Run locally

1. Install Python 3.12+ and uv.
2. Run `uv sync --locked`. For workflows and sandbox tests, install Node.js 22+
   and run `npm ci --prefix src/toolspan/worker`.
3. Copy `toolspan.example.toml` to `toolspan.toml`. Configure a least-privilege
   GitHub token in `TOOLSPAN_GITHUB_TOKEN` through your host's secret settings.
4. Configure your MCP host to launch `uv --directory /path/to/toolspan run toolspan --config toolspan.toml`
   over stdio.

Use `find_tools` to discover authorized tools and `invoke_tool` to invoke one. Each upstream
connection is configured by an operator. The allowlist governs discovery and
invocation. Choose audited read-only tools and restrict the token upstream.
The initial catalog is refreshed when the process restarts.

## Structure

- `src/toolspan/server.py` handles MCP transports, operator config, and process lifecycle.
- `src/toolspan/gateway.py` handles catalog search, allowlists, schema validation,
  deadlines, and result limits.
- `src/toolspan/workflow.py` manages workflow budgets, worker leases, and broker calls.
- `tests/` verifies protocol, security boundaries, and worker lifecycle.
- `docs/design.md` records the build plan and performance hypotheses.

Run checks with `uv run --locked ruff check .` and `uv run --locked pytest`.

## Run a workflow

`run_workflow` runs a JavaScript function body that returns a JSON value.
Pass the exact tool IDs discovered with `find_tools`. The guest can call
`invokeTool(toolId, args)` or `invokeTools([{ tool_id, arguments }])` for parallel
calls. Each reply is either `{ok: true, result}` or `{ok: false, error}`.

Example for a configured GitHub connector:

```js
const reply = invokeTool("github/list_pull_requests", {
  owner: "github", repo: "github-mcp-server", state: "open", perPage: 3,
});
if (!reply.ok) throw new Error(reply.error);
return JSON.parse(reply.result.content[0].text).map((pr) => pr.number);
```

Toolspan keeps up to two worker processes warm. Each gets one run at a time
and creates a fresh QuickJS runtime and context for that run. It retires a
worker after 32 successful runs, and discards it immediately on a failed
execution or timeout. Workflows use one connector with a deadline and limits
on guest memory, calls, and result size.

This release is for local single-user use. Connector credentials stay in the
Python gateway. Shared deployment requires OS-enforced isolation and tenant
policy. See [security boundaries and deployment gates](docs/security.md).

## Benchmark

Run `uv run --locked python -m benchmarks.github_prs --runs 24` for the fixture,
or pass `--config toolspan.toml --runs 6` for live GitHub MCP. Set `--owner` and
`--repo` to choose a repository with open PRs.

The benchmark compares parallel direct calls, cold QuickJS workers, and warm
workers. It verifies equal summaries and reports p50, p95, paired differences,
and result bytes. The results exclude model generation, turns, and tokens.
See [benchmark results](docs/pr-benchmark.md).

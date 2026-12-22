# Toolspan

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
- `tests/` verifies the gateway through fixture connectors.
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

The current worker uses a fresh QuickJS/WASM context and a disposable Node
process with restricted file access and an empty environment. Each run uses one
connector, with a deadline and limits on memory, calls, and response sizes.
Deploy this milestone for local single-user use. Shared hosting requires an
additional OS isolation boundary and a review of tenant policy.

## Benchmark

Run `uv run --locked python -m benchmarks.github_prs` for the fixture, or pass
`--config toolspan.toml` and choose a repository with open PRs for live GitHub MCP.
Both modes use the same call broker, tool scope, and parallel check lookups.
The benchmark uses a fixed workflow and reports local timings and comparable
response sizes. Model generation, token usage, and model turns are separate
measurements.

See [the first PR benchmark results](docs/pr-benchmark.md).

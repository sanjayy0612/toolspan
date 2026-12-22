# Toolspan

A self-hosted Python gateway for existing MCP tools. The first milestone is a
direct-call baseline for read-only GitHub workflows.

## Run locally

1. Install Python 3.12+ and uv.
2. Run `uv sync --locked`.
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

This milestone is a local, single-user direct gateway. The sandboxed `run_workflow` tool, cross-connector workflows, OAuth, and performance benchmark are planned.

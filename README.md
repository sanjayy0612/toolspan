<p align="center">
  <img src="docs/brand/toolspan-icon.png" alt="" width="160" height="160">
</p>

<h1 align="center">Toolspan</h1>

**Run a multi-step MCP workflow in one agent tool call.** Toolspan runs
model-written JavaScript in a local QuickJS/WASM worker, routes every call
through the same policy as a direct call, and returns the JSON the agent needs.

In one controlled Codex trial, a GitHub PR scan used **1,423 tokens with
Toolspan versus 12,275 with direct tools**. Both returned the same answer and
made the same three calls to GitHub. [Method and results](#benchmarks)

## How it works

```text
Agent ── stdio MCP ── Toolspan broker ── Streamable HTTP ── upstream MCP
                            │    ▲
                            ▼    │
                       QuickJS/WASM worker
```

| Tool | Use it to |
| --- | --- |
| `find_tools` | Discover allowed tools and their input schemas. |
| `invoke_tool` | Call one upstream tool and see its full response. |
| `run_workflow` | Run a JavaScript function body that calls allowed tools and returns JSON. |

The broker validates arguments and enforces the operator's allowlist. It keeps
connector credentials in Python. Workflows use one connector per run and have
limits on time, guest memory, call count, and response sizes. Warm workers reuse
the Node process and WASM module. Every run gets a fresh QuickJS runtime and
context.

## Quick start

Install Python 3.12+, uv, and Node.js 22+. From a Toolspan checkout:

```sh
uv sync --locked
npm ci --prefix src/toolspan/worker
cp -n toolspan.example.toml toolspan.toml
```

The example config enables GitHub's read-only pull request tools. Set
`TOOLSPAN_GITHUB_TOKEN` in the environment that launches your MCP host. Use a
least-privilege GitHub credential with access to the repository you want to
read. Keep the token in your secret manager or shell environment. The
configuration below forwards it by name.

### Connect an MCP host

Replace `/absolute/path/to/toolspan` with the checkout path. If your host
cannot find `uv` on its PATH, use the absolute executable path. The gateway
also needs Node on its PATH. Check your installed client version when using
older releases. These are standalone stdio configurations. Toolspan opens
its own upstream connection.

<details>
<summary>Codex</summary>

Add to `~/.codex/config.toml`, then start a new Codex session and check
`/mcp`.

```toml
[mcp_servers.toolspan]
command = "uv"
args = ["--directory", "/absolute/path/to/toolspan", "run", "--locked", "toolspan", "--config", "toolspan.toml"]
env_vars = ["TOOLSPAN_GITHUB_TOKEN"]
```

[Codex configuration reference](https://developers.openai.com/codex/config-reference)
</details>

<details>
<summary>Claude Code</summary>

Merge this into the project's `.mcp.json`. Launch Claude Code from the
environment where the token is set and check `/mcp`.

```json
{
  "mcpServers": {
    "toolspan": {
      "type": "stdio",
      "command": "uv",
      "args": ["--directory", "/absolute/path/to/toolspan", "run", "--locked", "toolspan", "--config", "toolspan.toml"],
      "env": {"TOOLSPAN_GITHUB_TOKEN": "${TOOLSPAN_GITHUB_TOKEN}"}
    }
  }
}
```

[Claude Code MCP configuration](https://code.claude.com/docs/en/mcp)
</details>

<details>
<summary>OpenCode</summary>

For OpenCode v2, merge this into `opencode.json` and check `opencode mcp list`.
`codemode: false` exposes Toolspan's tools directly.

```json
{
  "$schema": "https://opencode.ai/config.json",
  "mcp": {
    "servers": {
      "toolspan": {
        "type": "local",
        "command": ["uv", "--directory", "/absolute/path/to/toolspan", "run", "--locked", "toolspan", "--config", "toolspan.toml"],
        "environment": {"TOOLSPAN_GITHUB_TOKEN": "{env:TOOLSPAN_GITHUB_TOKEN}"},
        "codemode": false
      }
    }
  }
}
```

For OpenCode v1, put the `toolspan` object directly under `mcp` instead of
under `mcp.servers`, and omit `codemode`.

[OpenCode MCP configuration](https://opencode.ai/docs/mcp-servers/)
</details>

Ask your host to find open pull requests on `github/github-mcp-server` with
failing checks using Toolspan. For a simple lookup, use `invoke_tool`. For a
scan, list the PRs inside `run_workflow`, batch their check-run calls, and
return only failures. In the JavaScript body, use `invokeTool(toolId, args)`
for one call and `invokeTools([{ tool_id, arguments }])` for parallel calls.
Each reply is `{ok: true, result}` or `{ok: false, error}`.

## Benchmarks

### Real Codex model usage

The control pair scanned two PRs through the same Codex-owned GitHub
connection. Both paths completed without tool errors, returned the expected
answer, and made one listing and two check-run calls.

| Path | Agent tool calls | Input tokens | Cached input subset | Output tokens | Total tokens | Wall time |
| --- | ---: | ---: | ---: | ---: | ---: | ---: |
| Direct | 3 | 12,132 | 8,261 | 143 | 12,275 | 14.51 s |
| Toolspan | 1 | 1,194 | 0 | 229 | 1,423 | 12.71 s |

This is **88.4% fewer reported total tokens** for the control task. Removing
cached input from both totals gives **64.5% fewer tokens**. These are usage
counts, with no pricing model applied. A single control pair cannot establish
a general latency or cost advantage. See the other trials, including rejected
calls and an exploratory failure, in [host integration](docs/host-integration.md#codex-model-benchmark).

### Worker overhead without a model

| Workload | Paired rounds | Direct p50 / p95 | Cold p50 / p95 | Warm p50 / p95 |
| --- | ---: | ---: | ---: | ---: |
| Fixture with parallel PR checks | 24 | 62.83 / 63.85 ms | 126.22 / 152.42 ms | 64.70 / 68.15 ms |
| Live GitHub, two PRs | 6 | 4.67 / 8.21 s | 4.64 / 8.08 s | 4.73 / 5.95 s |

In the fixture, warm workers saved **62.10 ms** versus cold and added
**1.92 ms** versus direct calls by median paired difference. The live
sample did not establish a speedup over parallel direct calls. Read the
[raw samples, timeouts and response sizes](docs/pr-benchmark.md).

### Replay estimates

Fixed transcripts tokenized with `o200k_base` estimated **8,180 → 2,938
tokens** for a live-payload two-PR scan, but **2,278 → 2,743** for a live
single lookup, each compared with a narrow native direct baseline. These
estimates omit provider serialization, system prompts, reasoning, retries, and
cache behavior. [Replay method and results](docs/host-integration.md#token-estimate)

```sh
uv run --locked python -m benchmarks.github_prs --runs 24
uv run --locked python -m benchmarks.host_tokens

# Live GitHub runs require TOOLSPAN_GITHUB_TOKEN in the environment.
uv run --locked python -m benchmarks.github_prs --config toolspan.toml --prs 2 --runs 6
uv run --locked python -m benchmarks.codex_model --pairs 2
```

## Status and integration

Toolspan supports **local single-user, read-only workflows**. Live probes
cover GitHub PRs, Exa web search, and Gmail system-label metadata through
a host callback. Shared hosting
requires an OS-enforced isolation boundary and tenant policy. Python hosts
can also borrow an initialized MCP session or supply a policy-aware
dispatcher with `toolspan.embedded.open_executor`. That path preserves host
ownership of credentials and authorization. [Security boundaries](docs/security.md)
· [Host integration and verification status](docs/host-integration.md)

[Design](docs/design.md) · [Cloudflare comparison](docs/cloudflare-comparison.md)
· [Gmail compatibility](docs/gmail-compatibility.md)

## Development

`src/toolspan/server.py` serves MCP, `gateway.py` brokers calls,
`workflow.py` manages the worker pool, and `embedded.py` integrates with
application-owned connections. Tests live in `tests/` and reproducible
experiments live in `benchmarks/`.

```sh
uv run --locked ruff check .
uv run --locked pytest
```

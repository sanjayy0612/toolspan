<p align="center">
  <img src="docs/brand/toolspan-icon.png" alt="" width="128" height="128">
</p>

<h1 align="center">Toolspan</h1>

<p align="center"><strong>One workflow call. Many MCP tools. One answer.</strong></p>
<p align="center">Run JavaScript workflows locally and return the JSON your agent needs.</p>
<p align="center"><a href="#quick-start">Quick start</a> · <a href="#connectors">Connectors</a> · <a href="#security">Security</a></p>

Ask your agent **“Which open pull requests have failing checks?”** Toolspan lets it
fetch the PRs, check them in parallel, and return the failures in one workflow
call. The script can inspect the full tool replies within configured limits and
choose which fields to return.

```text
Agent ── stdio ── Toolspan ── HTTPS ── MCP connector
                     ↕
               QuickJS / WASM
```

| Tool | What it does |
| --- | --- |
| `find_tools` | Discover allowed tools and their schemas. |
| `invoke_tool` | Run one tool. Start here for a single lookup. |
| `run_workflow` | Run JavaScript that calls tools and returns JSON. |

Each workflow declares its tools and uses one connector. Use
`invokeTool(toolId, args)` for one call or
`invokeTools([{ tool_id, arguments }])` for a parallel batch. Check each
reply's `ok` field before using its result.

## Quick start

Install Python 3.12+, uv, and Node.js 22.13+. From a Toolspan checkout:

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
args = ["--project", "/absolute/path/to/toolspan", "run", "--locked", "toolspan", "--config", "/absolute/path/to/toolspan/toolspan.toml"]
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
      "args": ["--project", "/absolute/path/to/toolspan", "run", "--locked", "toolspan", "--config", "/absolute/path/to/toolspan/toolspan.toml"],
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
        "command": ["uv", "--project", "/absolute/path/to/toolspan", "run", "--locked", "toolspan", "--config", "/absolute/path/to/toolspan/toolspan.toml"],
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

## Connectors

| Connector | Setup |
| --- | --- |
| GitHub | The example config allows listing pull requests and reading their details and checks. |
| Context7 | Uncomment the optional section in [the example config](toolspan.example.toml), set `CONTEXT7_API_KEY`, and forward it through your MCP host if required. Use public documentation queries. |
| Gmail | Use an authorized host-owned dispatcher with the Python embedded executor. Start with the [read-only label probe](docs/gmail-compatibility.md). |

[Embed Toolspan in a Python application](docs/host-integration.md).

## Security

Toolspan runs as a local MCP server under your account. The Python gateway
owns connector credentials and checks the allowlist and tool arguments before
dispatch. A fresh QuickJS context runs each workflow under time, memory, call,
and result limits.

Put tools that change data in `ask_tools` and use a host that can show approval
prompts. The host must return an explicit approval for each call.
[Security boundaries, limits, and approval setup](docs/security.md).

## Benchmark

On a pinned four-PR GitHub fixture, four Codex runs per path gave these results.

| | Direct MCP tools | Toolspan |
| --- | ---: | ---: |
| Correct answers | 4 of 4 | 4 of 4 |
| Median total tokens | 33,818 | 9,782 |

Toolspan used **71% fewer median total tokens** in this comparison. One run
used 2.4× the direct-path total after a workflow failed and the agent retried
with individual calls. Eight later Toolspan-only runs with shorter replies
and clearer workflow guidance had a median of **5,328 tokens**.

These measurements cover one task and include model input and output.
Use direct calls for simple lookups. The fixture benchmark can be run with
`uv run --locked python -m benchmarks.codex_model --pairs 4`. It consumes
Codex model usage.

## Development

```sh
uv run --locked ruff check .
uv run --locked pytest
```

Apache-2.0. See [LICENSE](LICENSE).

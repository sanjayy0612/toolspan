<p align="center">
  <img src="docs/brand/toolspan-icon.png" alt="" width="160" height="160">
</p>

<h1 align="center">Toolspan</h1>

**Run a multi-step MCP workflow in one agent tool call.** Toolspan runs
model-written JavaScript in a local QuickJS/WASM worker, routes every call
through the same policy as a direct call, and returns the JSON the agent needs.

It helps when a task needs many tool calls but a small answer, such as "which
open PRs have failing checks?" For a single lookup, calling the tool directly
is cheaper. [Results, including where it loses](#benchmarks)

## How it works

```text
Agent ── stdio MCP ── Toolspan broker ── Streamable HTTP ── upstream MCP
                            │    ▲
                            ▼    │
                       QuickJS/WASM worker
```

| Tool | Use it to |
| --- | --- |
| `find_tools` | Discover allowed tools, their input schemas, and the fields they return. |
| `invoke_tool` | Call one upstream tool and see its full response. |
| `run_workflow` | Run a JavaScript function body that calls allowed tools and returns JSON. |

The broker validates arguments and enforces the operator's allowlist. It keeps
connector credentials in Python. Workflows use one connector per run and have
limits on time, guest memory, call count, and response sizes. A workflow can read
up to 2 MiB per tool result, while the model receives at most 64 KiB. Change the
defaults in [`[limits]`](docs/security.md#limits). Warm workers reuse
the Node process and WASM module. Every run gets a fresh QuickJS runtime and
context.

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

Ask your host to find open pull requests on `github/github-mcp-server` with
failing checks using Toolspan. For a simple lookup, use `invoke_tool`. For a
scan, list the PRs inside `run_workflow`, batch their check-run calls, and
return only failures. In the JavaScript body, use `invokeTool(toolId, args)`
for one call and `invokeTools([{ tool_id, arguments }])` for parallel calls.
Each reply is `{ok: true, data}` or `{ok: false, error}`, where `data` is the
tool's parsed output. The raw MCP result stays available as `result`.

## Ask before actions

List tools that change something under `ask_tools`. A person must then approve
every call, **including calls made from inside a script**:

```toml
[connectors.github]
read_tools = ["list_pull_requests", "pull_request_read"]
ask_tools = ["merge_pull_request"]
```

The script pauses at that line, your agent app shows the exact tool and
arguments, and the script continues from the same place after the answer. It is
not restarted, so earlier steps do not run twice. A no, a timeout, or an app
that cannot show the prompt means the action does not run.

Try it with a fake GitHub that changes nothing real. Register this command as an
MCP server, then ask your agent to merge the one PR whose checks pass:

```sh
uv --directory /absolute/path/to/toolspan run --locked python -m examples.approval_server --journal /tmp/toolspan-journal
```

The journal lists every call that ran.

To keep a history of what was asked, what you answered, and what happened, add
this as the first line of `toolspan.toml`:

```toml
approval_log = true
```

Toolspan then keeps a hidden folder for each project, with one file for each
agent session, in `~/.toolspan/approvals/`.

Approval protects only calls that go through
Toolspan. [How it works and its limits](docs/security.md#approval-for-actions)

## Benchmarks

### Real Codex model usage

`gpt-6-luna` at low effort scanned four PRs on a pinned fixture, four times with
GitHub's two PR tools and four times with Toolspan's three shipped tools. Both
got the same prompt, with no hints about tools or response shapes.

| | Direct tools | Toolspan |
| --- | ---: | ---: |
| Correct answers | 4 of 4 | 4 of 4 |
| Median total tokens | 33,818 | 9,782 |
| Token range | 33,818 in every run | 5,851 to 79,543 |
| Median tokens, excluding cached input | 12,247 | 4,942 |
| Failed tool calls | 0 | 3 |

**The saving is large but not reliable.** The median run used 71% fewer tokens.
One Toolspan run used 2.4 times as many as direct calls, after its first script
failed and it inspected the data call by call. Four pairs on one task cannot
show a general rate, a billing saving, or a latency advantage.
[Method and every run](docs/host-integration.md#codex-model-benchmark)

Those runs predate shorter replies and clearer script guidance. In eight later
Toolspan-only runs on the same task, the median fell to **5,328 tokens**, with a
range of 5,288 to 7,975. [Before and after](docs/host-integration.md#after-reducing-retries-and-reply-size)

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

A scripted replay sends the shipped tool definitions and replies through the
`o200k_base` tokenizer, without a model. Each row compares against a narrow
native baseline that exposes only the two tools the task needs.

| Task on the pinned fixture | Direct tools | Toolspan |
| --- | ---: | ---: |
| Scan four PRs for failing checks | 19,702 | 5,331 |
| Look up one PR's checks | 6,866 | 9,696 |

These estimates omit system prompts, reasoning, retries, and caching.
[Replay method](docs/host-integration.md#token-estimate)

```sh
uv run --locked python -m benchmarks.github_prs --runs 24
uv run --locked python -m benchmarks.host_tokens

# Live GitHub runs require TOOLSPAN_GITHUB_TOKEN in the environment.
uv run --locked python -m benchmarks.github_prs --config toolspan.toml --prs 2 --runs 6
uv run --locked python -m benchmarks.codex_model --live --pairs 4

# Spends Codex model usage. Uses the pinned fixture, no GitHub token needed.
uv run --locked python -m benchmarks.codex_model --pairs 4
```

## Status and integration

Toolspan supports **local, single-user workflows**. Tools are read-only unless
you list them in `ask_tools`. Approval has been tested only with a fake upstream. Live probes
cover GitHub PRs, Exa web search, and Gmail system-label metadata through
a host callback. Shared hosting
requires an OS-enforced isolation boundary and tenant policy. Python hosts
can also borrow an initialized MCP session or supply a policy-aware
dispatcher with `toolspan.embedded.open_executor`. That path preserves host
ownership of credentials and authorization. [Security boundaries](docs/security.md)
· [Host integration and verification status](docs/host-integration.md)

[What I learned](docs/findings.md) · [Design](docs/design.md) · [Cloudflare comparison](docs/cloudflare-comparison.md)
· [Gmail compatibility](docs/gmail-compatibility.md)

## Development

`src/toolspan/server.py` serves MCP, `approval.py` describes actions for review, `connectors.py` keeps upstream sessions
alive, `gateway.py` brokers calls, `limits.py` holds the limits,
`workflow.py` manages the worker pool, and `embedded.py` integrates with
application-owned connections. Tests live in `tests/` and reproducible
experiments live in `benchmarks/`.

```sh
uv run --locked ruff check .
uv run --locked pytest
```

## License

Copyright © 2026 sanjayy0612. Toolspan is licensed under the
[Apache License 2.0](LICENSE).

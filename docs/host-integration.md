# Host-owned MCP connections

Toolspan can borrow an application's initialized MCP sessions or use its
catalog and dispatcher callbacks. The application continues to own identity,
credentials, authorization prompts, and connection lifetime. Toolspan adds
a local read-tool allowlist, argument validation, one-connector workflow scope,
resource budgets, and an isolated JavaScript runtime.

## Integration paths

| Path | What can be reused | Evidence |
| --- | --- | --- |
| Python application | Pass an initialized MCP session or a host dispatcher via `HostConnection`. | In-memory MCP test verifies discovery, dispatch, denial, and session ownership. The live benchmark borrowed one GitHub MCP session for both paths. |
| Codex App Server | A client application can query and call the selected thread's configured MCP server. | A temporary thread successfully discovered and called a local fixture and the official read-only GitHub MCP server through Toolspan. The fixture and GitHub probe invoke one upstream tool each. |
| Claude Agent SDK | An application can expose Toolspan as an in-process custom tool and supply its own dispatcher. | Documented extension point. Reuse of a connector configured in the stock Claude app remains unverified. [Custom tools](https://code.claude.com/docs/en/agent-sdk/custom-tools) |
| OpenCode | Use its native Code Mode, the standalone Toolspan MCP server, or investigate a host plugin adapter. | OpenCode documents local MCP servers, native Code Mode and its plugin system. A Toolspan adapter to its existing dispatcher remains unverified. [MCP](https://opencode.ai/docs/mcp-servers/) · [Plugins](https://opencode.ai/docs/plugins/) |
| Standalone Toolspan gateway | The gateway opens its own configured sessions and serves standard stdio. | Existing gateway and benchmark. A standalone MCP server has no standard API to borrow its client's other server connections. |
| Connector-owned runtime | A provider can expose workflow execution from its own MCP server and retain its existing provider auth. | Architecture option. Requires the provider to integrate the runtime. [Cloudflare MCP wrappers](https://developers.cloudflare.com/agents/tools/codemode/api-reference/) |

A Codex App Server adapter must use the selected thread and connector
registration. The probe uses a temporary configuration and explicitly
read-only tools. It leaves user MCP configuration untouched. It does not
install a Codex plugin or register an agent-visible dynamic tool. The documented
dynamic-tool callback is a candidate for that follow-up. A production bridge
would need multiplexed RPC and approval handling. [Codex App Server protocol](https://developers.openai.com/codex/app-server)

## Python integration

```python
from toolspan.embedded import open_executor

# host_session is already initialized and owned by the application.
allowed = {"github": frozenset({"list_pull_requests", "pull_request_read"})}
async with open_executor({"github": host_session}, allowed) as executor:
    catalog = executor.gateway.find_tools("pull request")
    # Register catalog discovery and executor.run as functions in the host.
```

Use `HostConnection(list_page, dispatch)` when the host has its own
policy-aware dispatcher. Bind callbacks to one caller or trust domain and use
the same authorization path for direct and nested calls. MCP annotations
cannot substitute for an operator allowlist and upstream least privilege.

## Reproduction

```sh
uv run --locked python -m benchmarks.codex_access
uv run --locked python -m benchmarks.host_tokens
# Set TOOLSPAN_GITHUB_TOKEN in the launching environment for live runs.
uv run --locked python -m benchmarks.codex_access --github
uv run --locked python -m benchmarks.host_tokens --config toolspan.toml --prs 2
```

The GitHub Codex probe returned PR 4208 from the public GitHub MCP server using
Codex's configured connection. The Python executor received only callbacks.
A provider credential was still needed by Codex. No model turn ran.

## Token estimate

The benchmark executes real tool calls, checks results and upstream call counts
for equality, then replays fixed transcripts with the `o200k_base` tokenizer.
The three paths use the same authorized tools. The narrow native baseline
includes both authorized schemas up front. The other two paths use tool
discovery, then direct dispatch or a single workflow. Counts sum each turn's
full JSON input and output. A real provider can serialize and cache context
differently. The estimate excludes model reasoning, retries, system prompts,
and provider-specific overhead.

| Task | Narrow native direct | Discovery + direct | Discovery + workflow |
| --- | ---: | ---: | ---: |
| Fixture single check lookup | 293 | 625 | 748 |
| Fixture PR scan, four PRs | 1,922 | 2,428 | 1,186 |
| Live GitHub single check lookup | 2,278 | 2,611 | 2,743 |
| Live GitHub PR scan, two PRs | 8,180 | 8,654 | 2,938 |

The live PR scan replay used about 64% fewer tokens than the narrow direct
baseline. The live single lookup replay used about 20% more. These are
estimates on two tasks using live tool payloads. Model-generated workflows,
provider usage, correctness across a broader task suite, and billed-token
savings still need a controlled agent trial.

## A second connector for search workloads

The public [Exa MCP](https://exa.ai/mcp) was tested through Toolspan over
Streamable HTTP without a credential. Discovery returned both
`web_search_exa` and `web_fetch_exa`. A QuickJS workflow searched for the
official Python documentation using the required `query` and `objective`
inputs and returned a compact count of its result items.

```toml
[connectors.exa]
url = "https://mcp.exa.ai/mcp"
read_tools = ["web_search_exa", "web_fetch_exa"]
```

Search → fetch selected pages → extract cited facts would be a separate
benchmark for response-heavy workloads. Keep search queries public and
include a single-search baseline, since fetching and summarizing every hit
can increase work.

## Codex model benchmark

```sh
# Set TOOLSPAN_GITHUB_TOKEN in the launching environment.
uv run --locked python -m benchmarks.codex_model --pairs 2
```

The harness opens a temporary Codex-owned GitHub MCP connection using the
official read-only endpoint. Each model trial runs in a fresh ephemeral
thread with a fixed tool surface and no execution environment. Both surfaces
forward to the same GitHub connection through Codex App Server. The direct
surface exposes the two upstream tools. The workflow surface exposes one
dynamic tool that runs model-generated JavaScript in Toolspan. The harness
checks the final JSON answer against an independent tool run and checks
that each trial made one listing and two check-run calls.

The stock Codex configuration had no GitHub MCP registration. The harness
supplied a session-local registration and left the installed configuration
untouched. This is an App Server integration experiment. Persistent client
onboarding remains separate.

### Observed model usage

The first two verified pairs used `gpt-6-luna` with low reasoning effort.
Each direct run made one rejected tool attempt when it supplied a listing
argument outside the benchmark's exact query shape. The workflow runs made
one agent-facing tool call each. Both modes still made the same three
successful upstream calls.

| Pair | Mode | Input | Cached input (subset) | Output | Total | Wall time |
| --- | --- | ---: | ---: | ---: | ---: | ---: |
| 1 | Direct | 13,493 | 9,561 | 178 | 13,671 | 23.48 s |
| 1 | Workflow | 1,204 | 0 | 239 | 1,443 | 12.78 s |
| 2 | Workflow | 1,194 | 0 | 229 | 1,423 | 11.23 s |
| 2 | Direct | 13,485 | 9,555 | 176 | 13,661 | 37.34 s |

An earlier exploratory workflow failed to dispatch any upstream calls and
was excluded from the token comparison. Clarifying the synchronous function
body contract fixed that run class. These counts are reported by Codex App
Server and include cached input. They are usage observations for one task on
one repository and do not imply an equivalent reduction in billed cost.

### Control pair with no rejected calls

The harness normalized the listing query to the same page and filters in
both modes. Both completed and passed the answer and call-count checks with
no tool errors.

| Mode | Agent tool calls | Input | Cached input (subset) | Output | Total | Wall time |
| --- | ---: | ---: | ---: | ---: | ---: | ---: |
| Direct | 3 | 12,132 | 8,261 | 143 | 12,275 | 14.51 s |
| Workflow | 1 | 1,194 | 0 | 229 | 1,423 | 12.71 s |

The control used 88.4% fewer reported total tokens for this task. Excluding
cached input from both totals gives 4,014 and 1,423, or 64.5% fewer tokens.
That calculation is a usage comparison and does not apply provider pricing.

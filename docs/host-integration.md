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
includes both authorized schemas up front. The other two paths carry all three
Toolspan definitions, taken from the server, and use tool discovery followed by
direct dispatch or a single workflow. Replies are the text that the server
returns. Counts sum each turn's full JSON input and output. A real provider can
serialize and cache context differently. The estimate excludes model reasoning,
retries, system prompts, and provider-specific overhead.

| Task on the pinned fixture | Narrow native direct | Discovery + direct | Discovery + workflow |
| --- | ---: | ---: | ---: |
| Single check lookup | 6,866 | 9,569 | 9,696 |
| PR scan, four PRs | 19,702 | 23,536 | 5,331 |

On this surface the PR scan replay used about 73% fewer tokens than the narrow
direct baseline, and the single lookup used about 1.4 times as many. The
`find_tools` reply, about 1,320 tokens, is resent on every later turn. It lists
the field names of a declared output schema. In an earlier version,
sending GitHub's full schema for `pull_request_read` instead raised the reply to 5,882 tokens and cut the scan's
saving to about 13%.

### Earlier replay with abbreviated definitions

These figures predate that change. They used shortened, hand-written
definitions of the Toolspan tools and compact replies, without output schemas,
and a much smaller fixture. They do not describe the shipped interface.

| Task | Narrow native direct | Discovery + direct | Discovery + workflow |
| --- | ---: | ---: | ---: |
| Fixture single check lookup | 293 | 625 | 748 |
| Fixture PR scan, four PRs | 1,922 | 2,428 | 1,186 |
| Live GitHub single check lookup | 2,278 | 2,611 | 2,743 |
| Live GitHub PR scan, two PRs | 8,180 | 8,654 | 2,938 |

In that setup the live PR scan replay used about 64% fewer tokens than the
narrow direct baseline. The live single lookup replay used about 20% more. The
live rows have not been rerun with the current definitions. These are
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
# Pinned fixture. Spends Codex model usage. No GitHub token needed.
uv run --locked python -m benchmarks.codex_model --pairs 4
# Set TOOLSPAN_GITHUB_TOKEN in the launching environment for live GitHub.
uv run --locked python -m benchmarks.codex_model --live --pairs 4
```

The harness compares two sets of tools in fresh ephemeral Codex App Server
threads with no execution environment:

- **Direct** exposes the upstream `list_pull_requests` and `pull_request_read`.
- **Toolspan** exposes `find_tools`, `invoke_tool` and `run_workflow`. The
  definitions come from the running Toolspan server and every call goes through
  it over in-memory MCP streams.

Both arms get the same prompt and instructions. The prompt states the question
and the answer format. It names no tools, IDs, arguments or response shapes. The
model has to discover the upstream tools before it can write a workflow.

The default upstream is a pinned fixture: synthetic pull requests and check runs
shaped like the GitHub MCP server's output, served with that server's published
tool definitions. Two of the four PRs in scope have failing checks. One has only
passing, skipped and neutral checks, and one has cancelled and unfinished checks.
`--live` uses the official read-only GitHub endpoint through Codex's connection,
with `--repo` and `--prs` to choose the scope. The harness refuses to start when
the expected answer is empty, because a run that checks nothing would pass.

Pairs alternate which arm goes first. Each run prints one JSON line with its
answer, usage, latency, rejected calls and upstream calls. A run succeeds when
the turn completes with the correct answer. Failed, crashed and timed-out runs
stay in the results. The summary gives each arm's success rate, then median
input, cached input, output and total tokens and latency, once for all runs and
once for successful runs only. `runs_with_usage` shows how many runs reported
tokens.

Limits of the harness:

- Tool replies reach the model as MCP text content. A host that forwards
  structured content instead will use different token counts.
- Fixture latency has no upstream network time.
- Live PRs can change during a benchmark, while the expected answer is read once
  at the start.
- One task with two upstream tools does not represent large tool catalogs.

### Results on the pinned fixture

Recorded on 2026-12-22 with `gpt-6-luna`, low effort and `--pairs 4`. All eight
runs returned the correct answer.

| | Direct tools | Toolspan |
| --- | ---: | ---: |
| Correct answers | 4 of 4 | 4 of 4 |
| Median total tokens | 33,818 | 9,782 |
| Token range | 33,818 in every run | 5,851 to 79,543 |
| Median tokens, excluding cached input | 12,247 | 4,942 |
| Failed tool calls | 0 | 3 |

| Pair | Arm | Total tokens | Cached input (subset) | Output | Agent tool calls | Failed calls | Wall time |
| --- | --- | ---: | ---: | ---: | ---: | ---: | ---: |
| 1 | Direct | 33,818 | 21,571 | 275 | 5 | 0 | 70.32 s |
| 1 | Toolspan | 79,543 | 51,286 | 592 | 7 | 1 | 41.13 s |
| 2 | Toolspan | 8,816 | 4,851 | 513 | 3 | 1 | 28.40 s |
| 2 | Direct | 33,818 | 21,571 | 275 | 5 | 0 | 103.33 s |
| 3 | Direct | 33,818 | 21,571 | 275 | 5 | 0 | 60.59 s |
| 3 | Toolspan | 10,748 | 4,829 | 467 | 3 | 1 | 28.00 s |
| 4 | Toolspan | 5,851 | 2,320 | 326 | 2 | 0 | 10.56 s |
| 4 | Direct | 33,818 | 21,571 | 275 | 5 | 0 | 20.97 s |

Three of the four Toolspan runs had a script fail first. In pairs 2 and 3 it
tried to return more than 64 KiB and the model corrected it on the next call. In
pair 1 it read a field that did not exist, and the model then used seven tool
calls. The network was unstable during these runs, so do not compare the wall
times.

### After reducing retries and reply size

Recorded on 2026-12-22 with `gpt-6-luna`, low effort, on the same pinned fixture.
Only the Toolspan arm ran, eight times per version. Runs went in parallel.

| | Before | After |
| --- | ---: | ---: |
| Correct answers | 6 of 8 | 8 of 8 |
| Runs with a failed script | 7 | 2 |
| Median total tokens | 12,097 | 5,328 |
| Token range | 6,092 to 35,194 | 5,288 to 7,975 |

Most failures were scripts that returned whole replies and passed the 64 KiB limit.
The tool description now asks for one script that returns only what the answer needs.
Scripts read parsed output from `reply.data`, and a failed script's error names the
fields it received and the calls that failed. Replies are compact JSON. An
intermediate version without that request for one filtered script got 7 of 8 correct
with a median of 9,988. The wording was tuned on this task, so other tasks may
improve less.

### Earlier results with a hinted, single-tool surface

The figures in the next two sections, including the 88% reductions, came from an
earlier harness and **do not describe the shipped interface**. Its workflow arm
exposed one `run_workflow` tool with a custom description and skipped
`find_tools`. Its prompts gave the model the tool IDs, argument values and
response shapes. It also ran against live PRs without requiring any of them to
be failing, so an empty answer could pass. The numbers are kept as a record of
that experiment.

The stock Codex configuration had no GitHub MCP registration. That harness
supplied a session-local registration and left the installed configuration
untouched. It checked that each trial made one listing and two check-run calls.

#### Observed model usage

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

#### Control pair with no rejected calls

The harness normalized the listing query to the same page and filters in
both modes. Both completed and passed the answer and call-count checks with
no tool errors.

| Mode | Agent tool calls | Input | Cached input (subset) | Output | Total | Wall time |
| --- | ---: | ---: | ---: | ---: | ---: | ---: |
| Direct | 3 | 12,132 | 8,261 | 143 | 12,275 | 14.51 s |
| Workflow | 1 | 1,194 | 0 | 229 | 1,423 | 12.71 s |

The control used 88.4% fewer reported total tokens for this task, with the
hinted single-tool surface described above. Excluding
cached input from both totals gives 4,014 and 1,423, or 64.5% fewer tokens.
That calculation is a usage comparison and does not apply provider pricing.

### Warehouse model benchmark

Run the two arms with the same signed-in Codex CLI, model and number of trials:

```sh
uv run --locked python -m benchmarks.codex_model --warehouse --arm toolspan --pairs 4 --model gpt-6.2-sol
uv run --locked python -m benchmarks.codex_model --warehouse --arm codex_runner --pairs 4 --model gpt-6.2-sol
```

The fixture has 12 warehouses and 44 stock records per warehouse. Each trial
starts a fresh thread. The JSON rows record answer correctness, upstream calls,
rejected calls, and the App Server's cumulative token usage. Total tokens
include input and output from every model request in the turn, including tool
definitions and recovery attempts. Cached input and reported reasoning output
are shown separately and are already included in the total.

The `codex_runner` arm requests Codex Code Mode and registers deferred fixture
tools. Code Mode depends on the installed CLI and the resolved model. Verify
that the model used the built-in runner before interpreting the row as a
runner comparison. The completed item counts and dispatched fixture calls are
included for diagnosis. If runner execution cannot be confirmed, treat that
row as an unverified Code Mode trial.

In one completed low-effort warehouse trial on `gpt-6.2-sol`, Toolspan used
8,120 total tokens (7,801 input, 2,651 cached input, 319 output). The Code Mode
trial used 101,257 total tokens (100,893 input, 83,060 cached input, 364 output),
but showed only dynamic tool calls and did not demonstrate JavaScript runner
execution. Both answers were correct, and both reported zero reasoning output
tokens. The Code Mode number is therefore inconclusive as a runner comparison.

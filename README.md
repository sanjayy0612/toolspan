<p align="center"><img src="docs/brand/toolspan-icon.png" alt="" width="128" height="128"></p>

<h1 align="center">Toolspan</h1>

<p align="center"><strong>One workflow call. Many MCP tools. One answer.</strong></p>

Toolspan is a local [Model Context Protocol (MCP)](https://modelcontextprotocol.io/) server for coding agents and Python applications. It runs a JavaScript function body that can call upstream tools, combine their results, and return the JSON the agent needs.

Ask your agent **“Which open pull requests have failing checks?”** With Toolspan, the agent can list PRs, fetch their checks in parallel, and return the failures in one workflow call. Each upstream request still runs. The intermediate replies stay within the workflow unless it chooses to return them. For one lookup, call the tool directly.

[Quick start](#quick-start) · [Architecture](#architecture) · [Tool reference](#tool-reference) · [Connectors](#connectors) · [Security](#security) · [Benchmark](#benchmark) · [Development](#development)

## Architecture

```mermaid
flowchart LR
    Agent["AI agent or MCP host"] <-->|MCP over stdio| Server["Python MCP server"]
    Server <-->|Discovery and direct calls| Gateway["Python gateway<br/>Catalog, allowlist, validation, approvals"]
    Server <-->|Workflow body and JSON result| Runner["Workflow runner<br/>Worker lifecycle and budgets"]
    Runner <-->|Local JSON messages| Guest["Node worker<br/>QuickJS / WASM context"]
    Runner <-->|Mediated tool requests| Gateway
    Gateway <-->|Dispatch and replies| Connector["Connector session"]
    Connector <-->|Streamable HTTP over HTTPS| Tools["Upstream MCP server"]
```

The **server** exposes three MCP tools. The **gateway** loads the allowlisted catalog and checks each call before dispatch. The **workflow runner** leases a Node worker for the run and mediates requests from its fresh QuickJS context. The **connector** owns the upstream MCP session. In embedded mode, the Python application supplies its own initialized session or dispatcher.

## Quick start

Install Git, **Python 3.12 or newer**, and **Node.js 22.13 or newer** with npm. Install [uv](https://docs.astral.sh/uv/getting-started/installation/) with the command for your platform.

```sh
# macOS / Linux
curl -LsSf https://astral.sh/uv/install.sh | sh
```

```powershell
# Windows PowerShell
winget install --id=astral-sh.uv -e
```

Open a new shell if the installer updated your PATH. Run these commands on macOS, Linux, or Windows. If the repository is private, authenticate with GitHub first.

```sh
git clone https://github.com/sanjayy0612/toolspan.git
cd toolspan
uv sync --locked
npm ci --prefix src/toolspan/worker
```

Create your local config on the first setup.

```sh
# macOS / Linux
cp -n toolspan.example.toml toolspan.toml
export TOOLSPAN_GITHUB_TOKEN='<your GitHub token>'
```

```powershell
# Windows PowerShell
if (-not (Test-Path toolspan.toml)) { Copy-Item toolspan.example.toml toolspan.toml }
$env:TOOLSPAN_GITHUB_TOKEN = '<your GitHub token>'
```

The TOML file holds endpoint URLs, allowlists, limits, and **environment variable names**. It should contain no token values. Load the real token into the host environment using your secret manager or shell. For GitHub, use a credential accepted by the configured MCP endpoint with read access to the target repository.

From the checkout, run `uv run --locked toolspan --config toolspan.toml` to check that the server starts. It waits for MCP messages on stdin. Stop it with Ctrl+C, then let your MCP host launch its own instance. Verify end to end by asking the host to call Toolspan's `find_tools` with `{"query":"pull request"}`. Expect IDs such as `github/list_pull_requests` and `github/pull_request_read`.

## MCP host setup

Replace `/absolute/path/to/toolspan` with the checkout path. If your host
cannot find `uv` on its PATH, use the absolute executable path. The gateway
also needs Node on its PATH. Check your installed client version when using
older releases. These configurations launch a local stdio server. On Windows,
use an absolute path such as `C:/dev/toolspan` in the examples.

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

If the host cannot start Toolspan, check the absolute executable and config
paths and confirm Node is on the host process's PATH. If Toolspan starts but
discovery reports an unavailable connector, check the forwarded environment
variable name, credential permissions, and endpoint. Restart the host after
changing its environment. In Claude Code, approve the project MCP server
when prompted.

## Tool reference

These examples show MCP tool arguments. An MCP host passes them to Toolspan. The workflow example provides the JavaScript function body separately for readability. Enable the GitHub example connector and use a repository your credential can read.

### Discover tools with `find_tools`

```json
{"query":"pull request","limit":5}
```

Searches the allowed catalog and returns matching tool IDs and input schemas. Entries can include `output_fields` and `needs_approval`. Copy the exact ID and check the schema before calling a tool. A connector error entry means that connector is currently unavailable.

### Fetch one pull request with `invoke_tool`

```json
{
  "tool_id": "github/pull_request_read",
  "arguments": {
    "owner": "github",
    "repo": "github-mcp-server",
    "pullNumber": 1,
    "method": "get"
  }
}
```

Replace the repository and PR number as needed. Toolspan returns upstream MCP content and serializes structured content as JSON text when needed. Upstream tool failures surface as MCP tool errors.

```mermaid
sequenceDiagram
    participant H as MCP host
    participant G as Toolspan gateway
    participant U as Upstream MCP
    H->>G: invoke_tool with ID and arguments
    G->>G: Check allowlist, schema, and approval policy
    G->>U: Dispatch the authorized call
    U-->>G: Tool reply
    G-->>H: MCP content or tool error
```

### Check multiple PRs with `run_workflow`

Set `tool_ids` to `["github/list_pull_requests","github/pull_request_read"]` and pass the following body as the `code` string. It reads the first five open PRs, checks one page of up to 30 check runs for each PR, and returns failure names and per-PR lookup errors together.

```javascript
const owner = "github";
const repo = "github-mcp-server";
const checksTool = "github/pull_request_read";
const listed = invokeTool("github/list_pull_requests", {
  owner, repo, state: "open", perPage: 5,
});
if (!listed.ok) throw new Error(listed.error);

const page = Array.isArray(listed.data) ? listed.data : listed.data.pull_requests;
const prs = page.slice(0, 5);
const replies = prs.length ? invokeTools(prs.map(pr => ({
  tool_id: checksTool,
  arguments: {
    owner, repo, pullNumber: pr.number,
    method: "get_check_runs", perPage: 30,
  },
}))) : [];

const failing = [];
const errors = [];
const failureConclusions = ["failure", "timed_out", "action_required", "startup_failure"];
for (const [index, reply] of replies.entries()) {
  const number = prs[index].number;
  if (!reply.ok) {
    errors.push({number, error: reply.error});
    continue;
  }
  const checks = reply.data.check_runs
    .filter(check => failureConclusions.includes(check.conclusion))
    .map(check => check.name);
  if (checks.length) failing.push({number, checks});
}
return {checked: prs.length - errors.length, failing, errors};
```

Each batch reply corresponds to its input position. Check `ok` before accessing `data`, which Toolspan parses when the upstream output is JSON. A failed lookup is distinct from a successful lookup with no failures. This example covers only the requested pages. For a complete scan, paginate within the configured budgets and report any pages you could not read.

The body uses synchronous JavaScript and finishes with a top-level `return` of a JSON value. Declare every tool ID up front and use one connector per workflow. The server returns a JSON envelope with `result`. Its optional `call_report` mode defaults to `"failures"`. Use `"full"` for counts or `"none"` to omit the report.

#### Parallel tool invocation

```mermaid
sequenceDiagram
    participant J as QuickJS workflow
    participant G as Python broker and gateway
    participant U as Upstream MCP
    J->>G: invokeTools with a batch
    G->>G: Check batch shape, scope, and budget
    par First independent read
        G->>U: Validate and dispatch first read
        U-->>G: First reply
    and Second independent read
        G->>U: Validate and dispatch second read
        U-->>G: Second reply
    end
    G-->>J: Replies in input order
```

#### Multi-step execution

```mermaid
flowchart LR
    A["Agent sends code and tool IDs"] --> B["Runner validates scope and leases worker"]
    B --> C["Fresh QuickJS context lists PRs"]
    C --> D["Workflow builds checks batch"]
    D --> E["Gateway dispatches independent reads"]
    E --> F["Workflow combines failures and errors"]
    F --> G["Runner validates result size"]
    G --> H["Server returns JSON to the agent"]
```

## Connectors

| Connector | Setup |
| --- | --- |
| GitHub | The example config allows listing pull requests and reading their details and checks. |
| Context7 | Uncomment the optional section in [the example config](toolspan.example.toml), set `CONTEXT7_API_KEY`, and forward it through your MCP host if required. Use public documentation queries. |
| Gmail | Use an authorized host-owned dispatcher with the Python embedded executor. Start with the [read-only label probe](docs/gmail-compatibility.md). |

[Embed Toolspan in a Python application](docs/host-integration.md).

Standalone connectors use HTTPS Streamable HTTP endpoints. Add a named
`[connectors.<name>]` table with a URL and explicit `read_tools`. Add
`token_env` for bearer authentication and `headers` for provider options.
The standalone server does not perform an interactive upstream OAuth login.
Gmail's label probe verifies a host-owned callback. Broader Gmail operations
depend on what the host exposes and explicitly allows.

## Security

Toolspan is designed for a local, single-user process. The Python gateway
holds connector credentials. The worker starts with an empty environment,
and guest JavaScript requests tools through the broker. Both direct and
workflow calls pass through the same allowlist and JSON Schema validation.

```mermaid
flowchart LR
    Guest["QuickJS guest"] -->|Tool ID and JSON arguments| Broker["Trusted Python gateway"]
    Direct["Direct MCP call"] --> Broker
    Broker --> Policy{"Allowed tool and valid arguments?"}
    Policy -->|No| Stop["Refuse call"]
    Policy -->|Yes| Mode{"Listed in ask_tools?"}
    Mode -->|No| Upstream["Authorized connector session"]
    Mode -->|Yes| Host["MCP host presents exact arguments"]
    Host -->|Explicit approval| Upstream
    Host -->|Denied or unavailable| Stop
```

Put audited read operations in `read_tools`. Put tools that modify external
data in `ask_tools` so a person can review each call before dispatch. A host
that cannot request approval blocks the action. Give each connector the
least-privilege credential the upstream supports. Toolspan applies approvals
only to calls that pass through its gateway.

| Default limit | Value |
| --- | ---: |
| Workflow execution | 45 seconds |
| Guest memory | 64 MiB |
| Tool calls per workflow | 16 |
| One tool result inside the workflow | 2 MiB |
| Results in one workflow batch | 4 MiB |
| Direct response or final workflow output | 64 KiB |

Each run has a fresh QuickJS runtime and context. Result limits report errors
when exceeded. Upstream responses are buffered before the gateway checks their
size, so these limits do not cap the gateway's transport memory. Node's
permission flags and QuickJS isolation are scoped to Toolspan's local usage
model. [Security boundaries, approval logs, and detailed limits](docs/security.md)

## Benchmark

On a pinned four-PR GitHub fixture, `gpt-6-luna` at low effort received the
same PR-check prompt four times per path. The direct path exposed two GitHub
tools. The Toolspan path exposed its three shipped tools and performed the
checks inside a workflow.

| | Direct MCP tools | Toolspan |
| --- | ---: | ---: |
| Correct answers | 4 of 4 | 4 of 4 |
| Median total tokens | 33,818 | 9,782 |

Toolspan used **71% fewer median total tokens** in this comparison. One run
used 2.4× the direct-path total after a workflow failed and the agent retried
with individual calls. Eight later Toolspan-only runs with shorter replies
and clearer workflow guidance had a median of **5,328 tokens**.

These measurements cover one task and include model input and output. They
do not establish a general token saving, a billing saving, or lower latency.
Use direct calls for simple lookups. The fixture benchmark can be run with
`uv run --locked python -m benchmarks.codex_model --pairs 4`. It consumes
Codex model usage.

[Benchmark runner](benchmarks/codex_model.py) · [Pinned fixture](benchmarks/pinned_prs.py)

### macOS desktop automation prototype

A local prototype used Toolspan's embedded executor with Microsoft's Hybrid
Computer Use (HCU) server over stdio. HCU read and operated a disposable macOS
app. A prewritten Toolspan workflow used the app's state to decide whether to
request approval for a change, skip it, or stop for review. It verified
changes locally and returned only the outcome to the model.

On a MacBook Air M2, `gpt-6.2-sol` at low effort ran three matched cases.
Both paths used native HCU action batches for writes.

| | Direct HCU | Toolspan + HCU |
| --- | ---: | ---: |
| Verified outcomes | 3 of 3 | 3 of 3 |
| Total model tokens (input + output) | 3,501 | 1,754 |
| Model-visible tool calls | 7 | 3 |
| HCU calls | 9 | 9 |

Toolspan used **about 50% fewer model tokens** across these three cases. The
prototype used one disposable app, a prewritten workflow, and scripted
approvals. Interactive approvals, concurrent desktop use, and cancellation
remain unverified. [HCU source](https://github.com/microsoft/Hybrid-Computer-Use/tree/3dce91a97018837ea4bf5522924e6851ec2cb4a0) · [Toolspan embedded API](docs/host-integration.md)

A follow-up used `gpt-6-luna` at low effort on a new disposable app and
counted the tokens spent generating each workflow. Direct HCU passed all
three cases. The generated Toolspan workflows passed one of three and used
27% more tokens in the one case both paths passed. This test did not establish
token savings for newly generated workflows.

## Development

| Path | Responsibility |
| --- | --- |
| [`src/toolspan/server.py`](src/toolspan/server.py) | Stdio MCP interface and config loading |
| [`src/toolspan/gateway.py`](src/toolspan/gateway.py) | Discovery, argument validation, dispatch, and approvals |
| [`src/toolspan/connectors.py`](src/toolspan/connectors.py) | Upstream sessions and connector recovery |
| [`src/toolspan/workflow.py`](src/toolspan/workflow.py) and [`worker/run.mjs`](src/toolspan/worker/run.mjs) | Workflow lifecycle and JavaScript execution |
| [`src/toolspan/embedded.py`](src/toolspan/embedded.py) | Host-owned sessions and dispatch callbacks |
| [`tests/`](tests/) and [CI workflow](.github/workflows/ci.yml) | Unit and integration checks |
| [`benchmarks/`](benchmarks/) | Benchmarks and fixtures |

Use `uv.lock` for Python dependencies and the worker's npm lockfile for
JavaScript dependencies. After completing the quick start, run:

```sh
uv run --locked ruff check .
uv run --locked pytest
uv run --locked pytest tests/test_security_boundaries.py tests/test_workflow.py
```

Connector integration tests bind to loopback. When debugging discovery,
inspect the MCP host's server logs and any connector error from `find_tools`.
For a workflow failure, test the same tool ID and arguments with
`invoke_tool`, then rerun with `call_report: "full"`.

To add a compatible upstream, start with a separate TOML connector table
and allowlist only the tools you intend to expose. Smoke-test discovery and
a read against that connector. For a custom host dispatcher, use the
[Python integration guide](docs/host-integration.md).

Apache-2.0. See [LICENSE](LICENSE).

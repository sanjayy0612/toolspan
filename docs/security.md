# Security boundaries

Toolspan's current deployment target is a local, single-user MCP host. The
gateway and worker launcher are trusted code. Treat workflow source, tool
arguments, tool schemas, connector responses, and workflow results as untrusted
data. The operator must control installed dependencies, connector configuration,
and upstream credentials.

| Boundary | Current control | Requirement for shared deployment |
| --- | --- | --- |
| Host to gateway | Local stdio with operator-provided configuration. | Authenticate each caller, authorize against their tenant, and cap ingress and queue size. |
| Gateway to connector | Explicit read-tool allowlists, schema validation without remote reference retrieval, HTTPS connector URLs, and bounded call deadlines and results (see [Limits](#limits)). | Apply destination and redirect policy, validate resolved addresses, cap upstream response bytes during transport, and scope identity, caches, and quotas by tenant. |
| Workflow to broker | One connector and an explicit run-scoped set of tools. Only the broker uses the connector session. | Keep policy checks on the broker side. Bind each request to its run and principal. Approve writes on normalized arguments before dispatch and reconcile ambiguous outcomes before retry. |
| Guest to worker | QuickJS/WASM guest with bounded memory, stack, wall time, calls, and output. The guest receives a mediated call bridge. | Keep a separate OS isolation boundary around the worker. Deny network egress and unnecessary inherited descriptors, drop privileges, mount runtime dependencies read-only, and enforce host CPU, memory, and process limits. |
| Run to run | Workers are leased exclusively. Each run uses a fresh QuickJS runtime and context. Successful workers are reused for up to 32 runs. Failed, timed-out, or cancelled runs retire their worker. | Partition pools by trust domain. Enforce worker and queue quotas, and monitor retained process memory and cleanup failures. |
| Output to host | Tool and workflow data have output limits. Workflow errors are capped at about 500 characters and upstream error text at 1,000. Upstream error text is untrusted and labelled as an upstream rejection. Unexpected connector exceptions return a generic message, and only the exception type is logged. | Label content and provenance for downstream hosts. Log IDs, decisions and timings while omitting arguments, response bodies, workflow source, and secrets by default. |

Node's permission flags reduce unintended access by trusted runtime code. The
flags supplement QuickJS isolation. Use OS-enforced confinement before accepting
untrusted workflows in a shared deployment. [Node permission model](https://nodejs.org/api/permissions.html)

Codex provides a useful design precedent. The OS enforces capabilities, and
approval rules decide when an action requires a human decision. Toolspan should
make the same distinction at the broker, where the actual connector, tool, and
arguments are known. An approved action should still run inside the normal
isolation and resource budgets. [Codex sandbox and approval policies](https://learn.chatgpt.com/docs/sandboxing)

## Limits

Set limits in the optional `[limits]` table of `toolspan.toml`, or pass
`limits=Limits(...)` to `toolspan.embedded.open_executor`. Unknown keys and
nonpositive values are rejected at startup.

| Key | Default | When it is exceeded |
| --- | --- | --- |
| `result_bytes` | 64 KiB | A direct `invoke_tool` call or the final workflow output fails. |
| `guest_result_bytes` | 2 MiB | That call returns `{ok: false, error}` to the workflow. |
| `guest_batch_bytes` | 4 MiB | Results are fitted in request order. Each one that does not fit becomes `{ok: false, error}`. The others are delivered. |
| `guest_heap_bytes` | 64 MiB | The guest gets an out-of-memory error, or the run fails if a tool reply cannot be stored. |
| `workflow_timeout_seconds` | 45 | The run fails and its worker is retired. |
| `queue_timeout_seconds` | 15 | The run fails without starting. Queue time does not count toward the workflow deadline. |
| `approval_timeout_seconds` | 120 | The call is refused and the script continues. Waiting does not count toward the workflow deadline. |
| `max_calls` | 16 | `invokeTools` throws an error the workflow can catch. Nothing in that batch is dispatched. The run ends after 16 such refusals. |

Upstream results are measured as ASCII-escaped JSON, so most non-ASCII
characters count as 6 bytes. A call outside the run's scope or a malformed
batch always ends the run before anything is dispatched. A single tool call
request from the guest is limited to 256 KiB, or about twice `result_bytes` if
that is larger, and each upstream call to 20 seconds.

- **Upstream responses are buffered first.** The MCP SDK reads a whole response
  into gateway memory before Toolspan can measure it. These limits protect the
  model and the guest. They do not bound gateway memory.
- **The host may time out sooner.** Some MCP hosts apply their own tool timeout,
  which can be below 45 seconds. A queued run can take up to the queue and
  workflow timeouts combined. Raise the host timeout or lower these limits.
- **The heap limit is a WASM memory maximum.** QuickJS's own limit does not add
  up small allocations in this build. The worker process also needs memory for
  Node and message handling. With the defaults, each of two concurrent workers
  peaked at about 160 MB resident on 4 MiB of typical JSON and about 200 MB in
  the worst case measured (macOS, arm64). A reused worker keeps much of that
  memory until it is retired.

## Connector recovery

The standalone gateway supervises each connector separately and reconnects with
backoff. A connector that is down or missing its token disables only its own
tools. `find_tools` adds a `{connector, error}` entry for it, and calls return
an error that names the connector. Neither exposes the URL, the token, or the
underlying exception, and stderr records only exception types.

Each reconnect and each `notifications/tools/list_changed` reloads the catalog
through the operator allowlist. A failed reload keeps the last good catalog. An
upstream can therefore change the description and schema of an allowlisted tool
while Toolspan is running, but it cannot add a tool that is not on the list.

A call is repeated at most once, and only when its session was lost, within the
same 20-second deadline. The upstream may have run the first attempt. This is
acceptable only for `read_tools`. Calls to `ask_tools` are never repeated. Timeouts, tool
errors, protocol errors, and HTTP errors are never retried. Embedded hosts own
their connections, so none of this applies to them.

## Approval for actions

Tools in a connector's `ask_tools` take real actions, so a person must approve
every call. The rule applies equally to `invoke_tool` and to calls inside a
workflow, because both pass through the same check.

- **The script waits in place.** Its worker stays suspended in memory while the
  person decides, then continues from the same line. Nothing is replayed, so
  earlier reads and actions do not run again.
- **The person sees the exact call.** The prompt shows the tool ID and the full
  arguments, with unusual characters escaped. Those arguments are what runs.
  Arguments over 4,000 characters are refused without asking.
- **Anything except an explicit yes refuses the call.** That covers no, a closed
  prompt, a timeout, and a host that cannot show prompts.
- **Actions are never retried.** If a connection drops or a call times out, the
  error says that the action may have happened. If a run fails after an approved
  action, the error lists the actions it had started.

### Approval log

Set `approval_log = true` to keep a history in your home folder:

```
~/.toolspan/approvals/<project>-<id>/<start time>-<id>.jsonl
```

Each project has a folder, and each agent session that requests an action has a
file with one JSON line per event. It is off by default, because it stores the
arguments, which can contain private data. The folder is hidden and closed to
other users of the computer, but it is not secret from programs running as you,
including the agent. Lines with the same `request` value belong together.

The project comes from the host's MCP roots, as in Claude Code. Codex does not
send roots, so Toolspan uses the folder it was started in. Start it with
`uv --project`, because `uv --directory` changes that folder to Toolspan's own.
Embedded hosts pass `approval_log=ApprovalLog(path)` and choose the file.

| Event | Meaning |
| --- | --- |
| `session` | First line of a file. Names the project folder and the host. |
| `asked` | A script or agent requested this tool with these arguments. |
| `refused` | It did not run. `reason` says why, such as a no or a timeout. |
| `approved` | The host returned a yes. Written before the action is sent. |
| `not_run` | It was approved, but could not be sent. |
| `succeeded` | The upstream reported success. |
| `rejected` | The upstream returned an error. |
| `error` | No usable result. `reason` says whether the action may have happened. |

If a request or a yes cannot be recorded, the action does not run. A request
whose last event is `approved` was interrupted, so check the upstream. The log
shows the host's answer, not who gave it. It is a plain file that anything running
as you can edit, so it is not tamper-proof. Old files are never
deleted, and reads are not recorded.

### Limits of approval


- It covers only calls that pass through Toolspan. An agent with a shell or
  another connection to the same service can bypass it.
- The host shows the prompt and returns the answer. A host configured to accept
  prompts automatically approves for the person.
- A waiting script keeps one of the two workers. The host's own tool timeout may
  end the call while the person is deciding, in which case nothing runs.
- Restarting Toolspan discards a waiting script. It must be run again.
- Batched actions are asked about one at a time.

## Verification

Verify that the guest has no host runtime APIs, scope violations prevent
upstream dispatch, a denied batch cannot partially dispatch, timeouts retire
the worker, and a subsequent run cannot see the previous guest's state. For
shared deployments, verify the deployment's OS egress, filesystem, credential,
and resource isolation independently from the application tests.

The scope of a read-only run is still important. A read query sends arguments
to its connector, so separate connector credentials and enforce transfer policy
before enabling cross-connector runs. A tool's name or self-declared
annotations are hints. Configure authorizations explicitly and restrict the
upstream credential to the intended operation set.

The worker leases are exclusive because the QuickJS ASYNCIFY module supports
only one suspended host operation at a time. The bridge sends one batch at a
time. The trusted broker can overlap the upstream requests in that batch after
checking the entire batch. The worker acknowledges completion only after the
guest is disposed. [QuickJS ASYNCIFY module](https://github.com/justjake/quickjs-emscripten/blob/main/doc/quickjs-emscripten/classes/QuickJSAsyncWASMModule.md)

An explicit broker with denied guest egress is also the pattern used in
Cloudflare's Dynamic Workers. For remote Toolspan deployments, keep the
gateway-facing identity separate from each upstream credential and validate
credentials for the intended resource. [Cloudflare worker egress control](https://developers.cloudflare.com/dynamic-workers/usage/egress-control/) · [MCP security practices](https://modelcontextprotocol.io/docs/2026-07-28/tutorials/security/security_best_practices)

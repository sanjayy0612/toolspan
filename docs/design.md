# Toolspan

A self-hostable execution gateway for existing MCP connectors. Toolspan lets an agent discover authorized tools, compose multiple calls in a bounded execution, and return compact results. Toolspan is a working name. Other working names are ToolRelay and ToolCircuit. Package, domain, and trademark availability have yet to be cleared.

## Where it fits

- Cloudflare offers both its provider-specific API MCP server and reusable Code Mode components for MCP and OpenAPI. Cloudflare also offers MCP portals. Generic orchestration and gateway aggregation already exist. [Cloudflare execution architecture](https://blog.cloudflare.com/dynamic-workers/) · [Cloudflare MCP portals](https://developers.cloudflare.com/agents/model-context-protocol/cloudflare/mcp-portal/)
- Speakeasy's gateway already offers Python Code Mode across hosted, remote, and tunneled MCP members, alongside progressive and direct tool exposure. Self-hosted deployment, a small embeddable runtime, and published cross-connector performance and compatibility results are candidate differentiators to validate. [Speakeasy Code Mode](https://www.speakeasy.com/resources/code-mode)
- GitHub MCP already filters toolsets or specific tools and offers read-only operation. The gateway's hypothesis is that it reduces model turns and intermediate context for certain workloads while calling the same server. It does not increase upstream rate limits or eliminate calls required by the workflow. [GitHub toolset configuration](https://docs.github.com/en/copilot/how-tos/copilot-in-your-ide/customize-copilot/extend-copilot-with-tools-and-context/configure-toolsets) · [GitHub MCP server](https://github.com/github/github-mcp-server)

## Architecture

```text
MCP host or application SDK
        |
  Toolspan gateway  ---- catalog, identity, policy, tracing
        |
  execute request -> isolated runner
        |                  |
        |<-- typed tool call over bounded RPC
        |
  MCP connection manager -> GitHub MCP / Linear MCP / other servers
```

Expose three operations in the gateway: search authorized tool metadata, invoke a single tool directly, and execute a short program. Both execution paths call the same broker. The broker resolves the namespaced tool ID, verifies caller authorization and per-run allowlists, validates arguments against its current schema, applies budgets and routing policy, calls upstream, and normalizes the result without discarding provenance. The SDK can expose the same interfaces to applications without running a downstream MCP server.

Use TypeScript on Node for the gateway and JavaScript in a dedicated runner. Evaluate an established restricted runtime before building execution infrastructure. Pi's QuickJS/WASM package is an implementation reference. Compare its fit against an external isolation backend using workload startup time, resource enforcement, operational cost, and independent security review. Keep the runner contract language-neutral. [Pi Code Mode](https://github.com/earendil-works/pi/blob/main/packages/codemode/README.md)

Use an MCP SDK behind a narrow adapter. Discover tools through paginated tools/list and invoke via tools/call. Refresh authorization-scoped catalog entries on expiry or supported change notifications. Preserve structured results, content types, and tool-level versus protocol errors. Document handling of interactive flows and opaque non-text results before claiming compatibility. Scope early support to MCP tools and publish a matrix. Modern MCP 2026-07-28 uses per-request metadata and stateless discovery. Support legacy initialization and session behavior where connectors still require it. [MCP revision changes](https://blog.modelcontextprotocol.io/posts/2026-07-28/) · [MCP tools](https://modelcontextprotocol.io/specification/2026-07-28/server/tools)

## First implementation contract

- `find_tools(query)` returns bounded tool descriptions with qualified IDs, relevant input schemas, and a catalog version. Scope cached views to connector configuration and caller permissions.
- The planned `run_workflow` tool runs JavaScript with an async `call(toolId, args)` bridge. Bind identity, the tool subset and budgets on the trusted side. Return a rediscovery error if the caller's schema snapshot is stale.
- Return the compact final result and a trace ID to the host. Keep model selection and the model conversation in the host. A standards-compatible connector should require endpoint or process configuration and authorization settings. Record any exceptions in the compatibility matrix.

## Trust boundary

The gateway and connector workers own credentials. The runner receives a scoped execution context and a mediated tool call interface. Deny direct network and filesystem access. Limit run time, memory, output, fan-out, tool-call count and total upstream deadline. Propagate cancellation where supported and treat downstream state as uncertain after ambiguous failures. Treat connector tool descriptions, annotations and results as untrusted inputs. Classify side effects through operator policy and use upstream least privilege. Validate the policy at each invocation, including calls made through scripts.

Separate inbound identity from upstream delegated credentials. Bind upstream credentials to the user, tenant, and connector. Use connector-scoped OAuth where supported. Keep secrets out of scripts, prompts, logs and tool schemas. Restrict endpoint registration and egress by deployment policy. Plan for tenant isolation, credential rotation, audit retention and redacted traces before multi-user rollout. [MCP safety and consent](https://modelcontextprotocol.io/specification/2026-07-28) · [Authorization server discovery](https://modelcontextprotocol.io/specification/2026-07-28/basic/authorization/authorization-server-discovery)

A read-only tool can still send sensitive text to its provider as a query parameter. Start with single-connector runs. Enable cross-connector runs only for explicitly authorized combinations with narrowly scoped tools and a policy for which destinations may receive the data. Start the GitHub-to-Linear join with public or synthetic fixture data.

For shared deployments, evaluate a separate restricted worker with defense in depth, controlled egress, and no credential access. Node's `vm` module is unsuitable as an isolation boundary for generated code. AST validation may improve feedback. Enforce resource and permission limits at runtime. [Node VM documentation](https://nodejs.org/api/vm.html) · [gVisor security model](https://gvisor.dev/docs/architecture_guide/security/)

## Build sequence

1. **Connector and benchmark harness.** Implement read-only GitHub MCP over Streamable HTTP and local stdio. Run smoke workflows with a fixture server and a real GitHub repository. Measure an ordinary direct call before introducing the runtime. The first workflow lists open PRs, checks status for a bounded set, and returns a short report with PR links.
2. **Progressive discovery and execution.** Build a permission-filtered catalog with lexical search, schema retrieval, one JavaScript executor, normalized output and the shared broker. Start with precise tool allowlists and capped parallelism. Ship deterministic run traces without recording sensitive payloads by default.
3. **Second vendor and interoperability.** Add Linear remote MCP to verify that discovery, OAuth configuration, errors and result handling generalize. Demonstrate a read-only join from GitHub PRs to referenced Linear issues. Run protocol conformance and test two downstream hosts. Publish a connector/host matrix, including unsupported features. [Linear MCP configuration](https://linear.app/docs/mcp)
4. **Production read-only release.** Add per-tenant queues and quotas, distributed traces, cost accounting, dashboards from existing telemetry, operational runbooks, load and fault testing, and rollback for worker/runtime changes. Set performance and reliability targets from observed workload distributions.
5. **Writes and advanced features.** Introduce writes only with per-tool policy, approval bound to the exact parameters, idempotency where upstream supports it, audit records and partial-success reporting. Later evaluate opt-in workflow templates, schema-versioned caching, or a restricted workflow format for hosts that struggle to generate valid scripts. Report an unknown outcome when a write times out after dispatch. Require reconciliation before repeating it. Defer another language runtime and a custom dashboard until usage justifies each.

## Benchmark

Use the same model, connector identities, tool permissions, task fixtures and success criteria across modes. Compare a full catalog, a narrow preselected toolset, progressive discovery with direct invocation, and progressive discovery with scripted execution. Include a native host parallel-call path where available. Evaluate single calls, independent fan-out, dependent chains, cross-provider joins, and rate-limited or failing upstreams, with cold and warm caches reported separately.

Measure task correctness, policy denials, model turns, actual input/output tokens including retries, upstream call count, p50 and p95 latency, gateway overhead, errors, and timeout rate. Report model, tool, and execution time separately. Record success and failure together so a faster incorrect run cannot inflate the result. Use a pinned fixture corpus for repeatability and real-service runs to validate operational behavior. Target direct invocation for cheap single lookups and scripted execution for enough dependent work or intermediate data reduction to justify setup time. Measure where that crossover occurs.

## Initial sandbox decision

The Python gateway will use a separate worker process that runs QuickJS compiled
to WebAssembly. Reuse an established runtime where feasible. A fresh guest per
run will receive only an asynchronous broker call interface. Keep imports,
filesystem and network capabilities, and credentials out of the guest. Use
runtime memory and CPU limits, bound host-call output and fan-out, and have the
gateway enforce a wall-clock deadline and terminate the worker on expiry.

Measure cold and warm startup, runtime overhead, and memory against the direct
MCP baseline. Before shared deployment, evaluate an OS-level isolation layer
such as gVisor and test worker cleanup and containment. The first gateway
milestone now includes a local QuickJS worker and a direct-call benchmark. [Pi Code Mode implementation](https://github.com/earendil-works/pi/blob/main/packages/codemode/README.md)

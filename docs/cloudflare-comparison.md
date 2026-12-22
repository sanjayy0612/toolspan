# Toolspan and Cloudflare Code Mode

Both systems let a model submit a program that calls several tools and returns
a reduced result. Cloudflare already applies this pattern to its own API,
offers SDK components to wrap MCP servers or OpenAPI specs, and runs code over
multiple upstream MCP servers in a managed portal. [Cloudflare API Code Mode](https://blog.cloudflare.com/code-mode-mcp/) · [SDK reference](https://developers.cloudflare.com/agents/tools/codemode/api-reference/) · [MCP portal execution](https://blog.cloudflare.com/enterprise-mcp/#code-mode-with-mcp-server-portals-reduces-costs)

| Dimension | Toolspan today | Cloudflare |
| --- | --- | --- |
| Deployment and execution | Local Python gateway or library with warm Node workers and fresh QuickJS/WASM runtimes. Can run without Cloudflare infrastructure. | Managed portals run generated JavaScript in Dynamic Workers. The SDK also exposes an executor interface and a browser entry point. |
| Connection ownership | A standalone gateway opens configured upstream sessions. The embedded library can borrow an authorized host dispatcher or initialized session. The Codex adapter reused one Codex-owned GitHub MCP connection. | Portals centralize configured upstream MCP connections and governance. The SDK can wrap an existing MCP server and run code against its tools. |
| Agent tool surface | `find_tools`, `invoke_tool`, and `run_workflow`. Direct calls and workflows can use the same broker. | The portal offers Code Mode and conventional tool exposure. Its SDK can wrap an MCP server as one `code` tool or expose an OpenAPI spec via search and execution tools. |
| Current security and operating scope | Read-only operator allowlists, single-connector workflow scope, fresh guests, bounded execution, and a local test harness. Shared deployment still needs OS-enforced isolation and tenant policy. | Managed portal supports multi-server workflows, centralized audit, access policy and data loss prevention. |

Cloudflare reports reduced context for **tool definitions** in its portal
example. Toolspan's real Codex control measured **model-reported usage for an
entire two-PR task** on the same host and upstream. These numbers answer
different questions. A matched workload and deployment comparison would be
needed to compare performance or cost between the products. [Cloudflare portal measurement](https://blog.cloudflare.com/enterprise-mcp/#code-mode-with-mcp-server-portals-reduces-costs) · [Toolspan benchmark](host-integration.md#codex-model-benchmark)

Toolspan's concrete direction is a lightweight, independently deployable
executor for teams that want to retain their application's existing MCP
sessions and choose direct or scripted execution. The local GitHub, Exa and
Gmail callback probes establish initial interoperability. They leave
cross-connector policy, shared-hosting gates and wider client support open.

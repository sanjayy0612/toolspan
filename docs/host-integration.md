# Host-owned MCP connections

Toolspan can borrow an application's initialized MCP sessions or use its
catalog and dispatcher callbacks. The application continues to own identity,
credentials, authorization prompts, and connection lifetime. Toolspan adds
a local read-tool allowlist, argument validation, one-connector workflow scope,
resource budgets, and an isolated JavaScript runtime.

## Python integration

```python
from toolspan.embedded import open_executor

# host_session is already initialized and owned by the application.
allowed = {"github": frozenset({"list_pull_requests", "pull_request_read"})}
async with open_executor({"github": host_session}, allowed) as executor:
    catalog = await executor.gateway.search_tools("pull request")
    # Register catalog discovery and executor.run as functions in the host.
```

Use `HostConnection(list_page, dispatch)` when the host has its own
policy-aware dispatcher. Bind callbacks to one caller or trust domain and use
the same authorization path for direct and nested calls. MCP annotations
cannot substitute for an operator allowlist and upstream least privilege.

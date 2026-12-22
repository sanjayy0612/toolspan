# Gmail connector compatibility

Toolspan's embedded executor successfully used this chat's connected Gmail
dispatcher in a read-only compatibility probe. The host handled the
authenticated `list_labels` calls and returned only the two standard label
identifiers, `INBOX` and `UNREAD`. Toolspan made one direct call and one
sandboxed JavaScript call through the same allowlisted callback. Both
verified the expected system labels.

| Path | Connector calls | Result |
| --- | ---: | --- |
| Embedded direct call | 1 | Passed |
| Embedded QuickJS workflow | 1 | Passed |

The host projected the connector responses before crossing the bridge. No
profile data, labels created by the user, mailbox totals, message bodies,
subjects, or credentials were passed to the local process. The test performed
no Gmail writes and ran without a model.

This verifies callback-based integration with a live connector. A standalone
Toolspan subprocess still needs a configured Gmail MCP endpoint or a host that
exposes a Gmail dispatcher. The smoke test does not measure Gmail token or
latency savings.

## Reproduce with a host-owned callback

Run the deterministic tests using `uv run --locked pytest tests/test_gmail_bridge.py`.
For a live integration, call `verify(fetch)` in
[`benchmarks/gmail_bridge.py`](../benchmarks/gmail_bridge.py), or run
`uv run --locked python -m benchmarks.gmail_bridge` from a host that can
answer its JSON-line requests. For each request, call the host's authorized
`list_labels` tool and respond with `{"labels":[{"name":"INBOX"},{"name":"UNREAD"}]}`
only if those labels were actually present. Leave credentials inside the host.

A follow-up Gmail benchmark can use synthetic emails or an explicitly selected
read-only test slice with a search, a bounded set of thread reads, and a
structured summary. A single label lookup is an interoperability check.

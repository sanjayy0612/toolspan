# GitHub PR workflow benchmark

Both paths list four open PRs and fetch the first page of CI check runs for
each PR. Both use the same broker and parallel check lookups. The benchmark
alternates execution order and requires equal summaries for each pair. Each
path makes five MCP calls upstream. Each workflow starts a fresh worker.

| Upstream | Pairs | Direct median | Workflow median | Direct result bytes | Workflow result bytes |
| --- | ---: | ---: | ---: | ---: | ---: |
| Fixture with 30 ms per call | 20 | 62.8 ms | 122.9 ms | 4,521 | 88 |
| GitHub MCP, public github/github-mcp-server | 5 | 4,847 ms | 4,617 ms | 20,307 | 2 |

The fixture returned failing checks and isolates the runner overhead at about
60 ms on this machine. The live PR sample had zero failing checks in the scanned
pages, so the result serialized as an empty array. The byte counts measure
serialized response bodies and exclude MCP envelopes and model input.

Live direct samples (ms): 4847.15, 3943.98, 3841.22, 4928.92, 9829.92.
Live workflow samples (ms): 10393.49, 4534.76, 4617.20, 4372.96, 6137.00.
The variation and five-pair sample leave the sign of the speedup uncertain.
The test excludes model generation, turns, token counts, and tool discovery.

See the README for reproduction commands. Live results can change as PRs and
their CI statuses change.

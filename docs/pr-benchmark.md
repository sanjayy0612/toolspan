# GitHub PR workflow benchmark

## Earlier Codex comparison with a hinted tool

**These figures do not describe the shipped interface.** The Toolspan path used
one `run_workflow` tool with a custom description, skipped tool discovery, and
was given the tool IDs and response shapes. See the
[current harness and results](host-integration.md#codex-model-benchmark).

In the latest control pair, two fresh Codex sessions used `gpt-6-luna` at low
reasoning effort to check the first two open PRs in `github/github-mcp-server`.
Both paths used the same Codex-owned read-only GitHub MCP connection. Each
made three upstream calls and returned the same verified answer, with no tool
errors. Wall time includes Codex thread creation and the measured turn.
GitHub connection setup and reference verification ran before the timer.

| Path | Model-facing tool calls | Input tokens | Cached input subset | Output tokens | Total tokens | Wall time |
| --- | ---: | ---: | ---: | ---: | ---: | ---: |
| Direct GitHub tools | 3 | 12,132 | 8,261 | 143 | 12,275 | 13.47 s |
| Embedded Toolspan | 1 | 1,205 | 0 | 240 | 1,445 | 13.55 s |

Toolspan used **88.2% fewer reported tokens**. Excluding cached input leaves
4,014 direct tokens and 1,445 Toolspan tokens, a 64.0% reduction. Neither
calculation applies provider pricing. Toolspan took 0.08 s longer in this pair.
An [earlier control pair](host-integration.md#control-pair-with-no-rejected-calls)
also showed a token reduction, with a different latency outcome.

## Worker overhead without a model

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

## Warm-worker comparison

Each round runs direct, cold, and warm execution against the same gateway.
The order cycles through six permutations. One warmup run is excluded. Every
measured summary must match. A warm worker reuses the Node process and loaded
WASM module, with a new QuickJS runtime and context on every run.

| Upstream | Paired rounds | Direct p50 / p95 | Cold p50 / p95 | Warm p50 / p95 |
| --- | ---: | ---: | ---: | ---: |
| Fixture, 30 ms per call | 24 | 62.83 / 63.85 ms | 126.22 / 152.42 ms | 64.70 / 68.15 ms |
| Live GitHub MCP, two PRs | 6 | 4,670 / 8,214 ms | 4,638 / 8,077 ms | 4,726 / 5,954 ms |

The fixture's median paired difference was 1.92 ms slower than direct and
62.10 ms faster than cold. The median response was 4,521 bytes for direct
calls and 88 bytes for either workflow mode.

The first live warm-worker attempt used four PRs per round and aborted when a
workflow exceeded the 20-second whole-run deadline. The two-PR retry
completed all six rounds. Each mode made three MCP calls and returned an
equivalent summary. Median result size was 12,572 bytes direct and 2 bytes
for either workflow because the scanned PRs had no failing checks.

Live warm results were 28.67 ms faster than direct and 108.15 ms faster than
cold by median paired difference. The unpaired warm median was higher than
both. With six rounds, p95 is the maximum observed time. Provider variation
dominates these samples, so the live run does not establish a speedup over
direct calls.

Direct samples (ms): 8213.61, 4024.26, 4399.36, 3934.45, 4940.89, 5898.53.
Cold samples (ms): 8076.57, 4673.11, 3896.80, 4603.79, 4037.67, 6730.89.
Warm samples (ms): 5638.20, 4860.80, 4286.91, 4199.80, 4591.84, 5953.65.

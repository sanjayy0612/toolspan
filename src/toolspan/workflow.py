"""Run a bounded JavaScript workflow in a restricted QuickJS worker."""

import asyncio
import json
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from dataclasses import dataclass, replace
from pathlib import Path
from shutil import which

from toolspan.approval import Approver
from toolspan.gateway import Gateway, GatewayError, rejection_message
from toolspan.limits import KIB, format_bytes

WORKER = Path(__file__).with_name("worker")
# Bounds each line from the guest to the host. Replies to the guest have their own limits.
MIN_LINE_LIMIT = 256 * KIB
# Batches refused for exceeding the call budget before the run is stopped.
MAX_REFUSED_BATCHES = 16
BATCH_OVERFLOW = (
    "The result does not fit in the workflow batch size limit. Request it in a smaller batch."
)
MAX_FIELD_NAMES = 500
MAX_LISTED_FAILURES = 5
NODE_REQUIRED = "Node.js 22.13 or later is required to run workflows."
NODE_INVALID_OPTION = 9


def field_names(result: dict) -> str:
    """Name the fields of one reply's data, without any values, to help correct a script."""
    data = result.get("structuredContent")
    if data is None:
        items = result.get("content", [])
        try:
            data = json.loads("\n".join(i["text"] for i in items if i.get("type") == "text"))
        except (ValueError, RecursionError):
            return "text"

    def walk(value: object, depth: int) -> str:
        if depth > 4:
            return ""
        if isinstance(value, dict):
            names = list(value)[:50]
            return "{" + ", ".join(name + walk(value[name], depth + 1) for name in names) + "}"
        if isinstance(value, list):
            # Optional fields can be missing from the first item.
            rows = [row for row in value[:20] if isinstance(row, dict)]
            merged = {key: field for row in reversed(rows) for key, field in row.items()}
            order = dict.fromkeys(key for row in rows for key in row)
            return "[" + (walk({key: merged[key] for key in order}, depth) if rows else "") + "]"
        return ""

    text = walk(data, 0) or type(data).__name__
    return text if len(text) <= MAX_FIELD_NAMES else text[:MAX_FIELD_NAMES] + "..."


def recovery_notes(call_report: dict, samples: dict[str, dict]) -> str:
    """Say what a failed run learned, so that the model need not repeat calls to find out."""
    notes = ""
    if failures := call_report["failures"]:
        listed = "; ".join(
            f"call {row['call']} ({row['tool_id']}): {row['error']}"
            for row in failures[:MAX_LISTED_FAILURES]
        )
        more = " and more" if len(failures) > MAX_LISTED_FAILURES else ""
        notes += (
            f"\n{len(failures)} of {call_report['attempted']} tool calls failed: {listed}{more}"
        )
    if samples:
        shapes = "\n".join(f"{tool_id}: {field_names(r)}" for tool_id, r in samples.items())
        notes += f"\nFields in reply.data:\n{shapes}"
    return notes


@dataclass
class Worker:
    process: asyncio.subprocess.Process
    completed_runs: int = 0

    async def close(self) -> None:
        if self.process.returncode is None:
            try:
                self.process.kill()
            except ProcessLookupError:
                pass
        await self.process.wait()


class Approvals:
    """Ask for one approval at a time and stop the workflow's clock while a person decides.

    The guest stays suspended in memory, so nothing it already did runs again.
    """

    def __init__(self, approve: Approver, clock: asyncio.Timeout) -> None:
        self._approve = approve
        self._clock = clock
        self._turn = asyncio.Lock()
        self._waiting = 0
        self._left = 0.0
        self.approved: list[str] = []

    async def approve(self, tool_id: str, arguments: dict) -> bool:
        answer = await self._approve(tool_id, arguments)
        if answer is True:
            self.approved.append(tool_id)
        return answer

    @asynccontextmanager
    async def hold(self) -> AsyncIterator[None]:
        loop = asyncio.get_running_loop()
        if self._waiting == 0:
            self._left = self._clock.when() - loop.time()
            self._clock.reschedule(None)
        self._waiting += 1
        try:
            async with self._turn:
                yield
        finally:
            self._waiting -= 1
            if self._waiting == 0:
                self._clock.reschedule(loop.time() + self._left)


class WorkflowRunner:
    def __init__(
        self,
        gateway: Gateway,
        timeout: float | None = None,
        *,
        reuse_workers: bool = True,
        max_runs_per_worker: int = 32,
        approve: Approver | None = None,
    ) -> None:
        if max_runs_per_worker < 1:
            raise ValueError("Worker rotation limit must be positive.")
        self.gateway = gateway
        self.approve = approve
        self.limits = gateway.limits
        if timeout is not None:
            self.limits = replace(self.limits, workflow_timeout_seconds=timeout)
        # A result is JSON inside a JSON line, so escaping can double its size.
        self.line_limit = max(MIN_LINE_LIMIT, 2 * self.limits.result_bytes + KIB)
        self.reuse_workers = reuse_workers
        self.max_runs_per_worker = max_runs_per_worker
        self.slots = asyncio.Semaphore(2)
        self._idle: list[Worker] = []
        self._active = False

    async def __aenter__(self):
        self._active = True
        return self

    async def __aexit__(self, *exc):
        self._active = False
        idle, self._idle = self._idle, []
        await asyncio.gather(*(worker.close() for worker in idle))

    async def _start(self) -> Worker:
        node = which("node")
        if node is None:
            raise GatewayError(NODE_REQUIRED)
        if not (WORKER / "node_modules" / "quickjs-emscripten").is_dir():
            raise GatewayError(
                "Workflow dependencies are missing. Run npm ci --prefix src/toolspan/worker."
            )
        process = await asyncio.create_subprocess_exec(
            node,
            "--permission",
            f"--allow-fs-read={WORKER}",
            str(WORKER / "run.mjs"),
            str(self.limits.guest_heap_bytes),
            stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.DEVNULL,
            env={},
            limit=self.line_limit,
        )
        return Worker(process)

    async def _lease(self) -> Worker:
        while self._idle:
            worker = self._idle.pop()
            if worker.process.returncode is None:
                return worker
            await worker.close()
        return await self._start()

    @asynccontextmanager
    async def _slot(self):
        wait = self.limits.queue_timeout_seconds
        try:
            async with asyncio.timeout(wait):
                await self.slots.acquire()
        except TimeoutError:
            raise GatewayError(
                f"Workflow waited {wait:g} s for a free worker and did not start. Try again later."
            ) from None
        try:
            yield
        finally:
            self.slots.release()

    async def run(
        self,
        code: str,
        tool_ids: list[str],
        *,
        approve: Approver | None = None,
        include_call_report: bool = False,
    ) -> object:
        if not 1 <= len(code.encode()) <= 16 * 1024:
            raise GatewayError("Workflow code must be between 1 byte and 16 KiB.")
        allowed = frozenset(tool_ids)
        await self.gateway.prepare(allowed)
        if not allowed or not allowed <= self.gateway.catalog.keys():
            raise GatewayError("Select available tool IDs before running a workflow.")
        if len({tool_id.split("/", 1)[0] for tool_id in allowed}) != 1:
            raise GatewayError("A workflow may use one connector.")
        approvals = None
        call_report = {"attempted": 0, "succeeded": 0, "failed": 0, "failures": []}
        samples: dict[str, dict] = {}
        try:
            async with (
                self._slot(),
                asyncio.timeout(self.limits.workflow_timeout_seconds) as clock,
            ):
                if approve := approve or self.approve:
                    approvals = Approvals(approve, clock)
                worker = await self._lease()
                reusable = False
                try:
                    result = await self._exchange(
                        worker.process, code, allowed, approvals, call_report, samples
                    )
                    worker.completed_runs += 1
                    reusable = (
                        self._active
                        and self.reuse_workers
                        and worker.completed_runs < self.max_runs_per_worker
                        and worker.process.returncode is None
                    )
                    if include_call_report:
                        return {"result": result, "call_report": call_report}
                    return result
                finally:
                    if reusable:
                        self._idle.append(worker)
                    else:
                        await worker.close()
        except TimeoutError:
            error = "Workflow exceeded its deadline."
        except (OSError, ValueError, RecursionError):
            error = "The workflow worker failed."
        except GatewayError as exc:
            error = str(exc)
        if approvals and approvals.approved:
            # Running the script again would repeat these, so the model must know about them.
            error += (
                f" Actions already approved and started in this run: "
                f"{', '.join(approvals.approved)}. Check them before running it again."
            )
        raise GatewayError(error + recovery_notes(call_report, samples))

    async def _exchange(
        self,
        process,
        code: str,
        allowed: frozenset[str],
        approvals: Approvals | None,
        call_report: dict,
        samples: dict[str, dict],
    ) -> object:
        async def send(line: str) -> None:
            process.stdin.write(line.encode() + b"\n")
            await process.stdin.drain()

        limits = self.limits
        request = {
            "code": code,
            "timeout_ms": int(limits.workflow_timeout_seconds * 1000),
            "result_bytes": limits.result_bytes,
            "result_limit": format_bytes(limits.result_bytes),
        }
        try:
            await send(json.dumps(request))
        except ConnectionError:
            pass  # The worker already exited. The empty read below reports why.
        remaining = limits.max_calls
        refused = 0
        # Every pass spends a call, spends a refusal, or ends the run.
        while True:
            try:
                raw = await process.stdout.readline()
            except ValueError:
                raise GatewayError(
                    f"Workflow tool call request exceeds {format_bytes(self.line_limit)}."
                ) from None
            if not raw:
                if await process.wait() == NODE_INVALID_OPTION:
                    raise GatewayError(NODE_REQUIRED)
                raise GatewayError("The workflow worker exited unexpectedly.")
            message = json.loads(raw)
            if message["kind"] == "result":
                payload = message["payload"]
                if len(payload.encode()) > limits.result_bytes:
                    break
                return json.loads(payload)
            if message["kind"] == "error":
                raise GatewayError(f"Workflow failed. {message['message']}")
            if message["kind"] != "calls":
                break

            calls = self._check_batch(message["payload"], allowed)
            if len(calls) > remaining:
                refused += 1
                if refused > MAX_REFUSED_BATCHES:
                    raise GatewayError(
                        "Workflow kept calling tools after exceeding its call budget."
                    )
                error = (
                    f"This batch exceeds the call budget of {limits.max_calls} per workflow: "
                    f"{len(calls)} requested, {remaining} remaining."
                )
                await send(json.dumps({"ok": False, "error": error}))
                continue
            remaining -= len(calls)
            replies = await asyncio.gather(*(self._invoke(call, approvals) for call in calls))
            fitted = self._fit(replies)
            for call, outcome in zip(calls, replies, strict=True):
                call_report["attempted"] += 1
                if outcome["ok"]:
                    call_report["succeeded"] += 1
                    samples.setdefault(call["tool_id"], outcome["result"])
                else:
                    call_report["failed"] += 1
                    call_report["failures"].append(
                        {
                            "call": call_report["attempted"],
                            "tool_id": call["tool_id"],
                            "error": outcome["error"],
                        }
                    )
            await send(f'{{"ok": true, "results": [{", ".join(fitted)}]}}')
        raise GatewayError("Workflow failed. Return a JSON value within the execution limits.")

    def _check_batch(self, payload: str, allowed: frozenset[str]) -> list[dict]:
        """Validate a whole batch before any of its calls can be dispatched."""
        try:
            calls = json.loads(payload)
        except (ValueError, RecursionError):
            raise GatewayError("Malformed workflow call.") from None
        if not isinstance(calls, list) or not calls:
            raise GatewayError("A workflow batch must be a list with at least one call.")
        for call in calls:
            if (
                not isinstance(call, dict)
                or not isinstance(call.get("tool_id"), str)
                or call["tool_id"] not in allowed
                or not isinstance(call.get("arguments"), dict)
            ):
                raise GatewayError("Workflow call is outside its scope or malformed.")
        return calls

    def _fit(self, replies: list[dict]) -> list[str]:
        """Encode replies in request order, replacing each result that does not fit the batch."""
        # ASCII escapes keep U+2028 and U+2029, which Node's readline treats as line breaks,
        # out of the frame.
        encoded, used = [], 0
        for index, reply in enumerate(replies):
            line = json.dumps(reply, allow_nan=False)
            if reply["ok"] and used + len(line) > self.limits.guest_batch_bytes:
                replies[index] = {"ok": False, "error": BATCH_OVERFLOW}
                line = json.dumps(replies[index])
            used += len(line)
            encoded.append(line)
        return encoded

    async def _invoke(self, call: dict, approvals: Approvals | None) -> dict:
        try:
            result = await self.gateway.invoke_tool(
                call["tool_id"],
                call["arguments"],
                max_result_bytes=self.limits.guest_result_bytes,
                approve=approvals and approvals.approve,
                hold=approvals and approvals.hold(),
            )
        except GatewayError as exc:
            return {"ok": False, "error": str(exc)}
        if result.get("isError"):
            return {"ok": False, "error": rejection_message(result)}
        return {"ok": True, "result": result}

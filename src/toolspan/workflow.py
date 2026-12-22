"""Run a bounded JavaScript workflow in a restricted QuickJS worker."""

import asyncio
import json
from dataclasses import dataclass
from pathlib import Path
from shutil import which

from toolspan.gateway import Gateway, GatewayError, rejection_message

WORKER = Path(__file__).with_name("worker")
MAX_CALLS = 16
MAX_OUTPUT = 64 * 1024
WIRE_LIMIT = 256 * 1024
NODE_REQUIRED = "Node.js 22.13 or later is required to run workflows."
NODE_INVALID_OPTION = 9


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


class WorkflowRunner:
    def __init__(
        self,
        gateway: Gateway,
        timeout: float = 20,
        *,
        reuse_workers: bool = True,
        max_runs_per_worker: int = 32,
    ) -> None:
        if max_runs_per_worker < 1:
            raise ValueError("Worker rotation limit must be positive.")
        self.gateway = gateway
        self.timeout = timeout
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
            stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.DEVNULL,
            env={},
            limit=WIRE_LIMIT,
        )
        return Worker(process)

    async def _lease(self) -> Worker:
        while self._idle:
            worker = self._idle.pop()
            if worker.process.returncode is None:
                return worker
            await worker.close()
        return await self._start()

    async def run(self, code: str, tool_ids: list[str]) -> object:
        if not 1 <= len(code.encode()) <= 16 * 1024:
            raise GatewayError("Workflow code must be between 1 byte and 16 KiB.")
        allowed = frozenset(tool_ids)
        await self.gateway.prepare(allowed)
        if not allowed or not allowed <= self.gateway.catalog.keys():
            raise GatewayError("Select available tool IDs before running a workflow.")
        if len({tool_id.split("/", 1)[0] for tool_id in allowed}) != 1:
            raise GatewayError("A workflow may use one connector.")
        try:
            async with asyncio.timeout(self.timeout), self.slots:
                worker = await self._lease()
                reusable = False
                try:
                    result = await self._exchange(worker.process, code, allowed)
                    worker.completed_runs += 1
                    reusable = (
                        self._active
                        and self.reuse_workers
                        and worker.completed_runs < self.max_runs_per_worker
                        and worker.process.returncode is None
                    )
                    return result
                finally:
                    if reusable:
                        self._idle.append(worker)
                    else:
                        await worker.close()
        except TimeoutError:
            raise GatewayError("Workflow exceeded its deadline.") from None
        except (OSError, ValueError, RecursionError):
            raise GatewayError("The workflow worker failed.") from None

    async def _exchange(self, process, code: str, allowed: frozenset[str]) -> object:
        async def send(message: dict) -> None:
            process.stdin.write(json.dumps(message, allow_nan=False).encode() + b"\n")
            await process.stdin.drain()

        try:
            await send({"code": code, "timeout_ms": int(self.timeout * 1000)})
        except ConnectionError:
            pass  # The worker already exited. The empty read below reports why.
        remaining = MAX_CALLS
        for _ in range(MAX_CALLS + 1):
            raw = await process.stdout.readline()
            if not raw:
                if await process.wait() == NODE_INVALID_OPTION:
                    raise GatewayError(NODE_REQUIRED)
                raise GatewayError("The workflow worker exited unexpectedly.")
            message = json.loads(raw)
            if message["kind"] == "result":
                payload = message["payload"]
                if len(payload.encode()) > MAX_OUTPUT:
                    break
                return json.loads(payload)
            if message["kind"] == "error":
                raise GatewayError(f"Workflow failed. {message['message']}")
            if message["kind"] != "calls":
                break

            try:
                calls = json.loads(message["payload"])
                if not isinstance(calls, list) or not 1 <= len(calls) <= remaining:
                    raise GatewayError("Workflow call budget exceeded or invalid batch.")
                remaining -= len(calls)
                for call in calls:
                    if (
                        not isinstance(call, dict)
                        or not isinstance(call.get("tool_id"), str)
                        or call["tool_id"] not in allowed
                        or not isinstance(call.get("arguments"), dict)
                    ):
                        raise GatewayError("Workflow call is outside its scope or malformed.")
                results = await asyncio.gather(*(self._invoke(call) for call in calls))
                if len(json.dumps(results).encode()) > WIRE_LIMIT:
                    raise GatewayError("Workflow batch result exceeds the size limit.")
                reply = {"ok": True, "results": results}
            except (GatewayError, ValueError, RecursionError) as exc:
                if isinstance(exc, GatewayError):
                    raise
                raise GatewayError("Malformed workflow call.") from None
            await send(reply)
        raise GatewayError("Workflow failed. Return a JSON value within the execution limits.")

    async def _invoke(self, call: dict) -> dict:
        try:
            result = await self.gateway.invoke_tool(call["tool_id"], call["arguments"])
        except GatewayError as exc:
            return {"ok": False, "error": str(exc)}
        if result.get("isError"):
            return {"ok": False, "error": rejection_message(result)}
        return {"ok": True, "result": result}

"""Run a bounded JavaScript workflow in a disposable QuickJS worker."""

import asyncio
import json
from pathlib import Path
from shutil import which

from toolspan.gateway import Gateway, GatewayError

WORKER = Path(__file__).with_name("worker")
MAX_CALLS = 16
MAX_OUTPUT = 64 * 1024
WIRE_LIMIT = 256 * 1024


class WorkflowRunner:
    def __init__(self, gateway: Gateway, timeout: float = 20) -> None:
        self.gateway = gateway
        self.timeout = timeout
        self.slots = asyncio.Semaphore(2)

    async def run(self, code: str, tool_ids: list[str]) -> object:
        if not 1 <= len(code.encode()) <= 16 * 1024:
            raise GatewayError("Workflow code must be between 1 byte and 16 KiB.")
        allowed = frozenset(tool_ids)
        if not allowed or not allowed <= self.gateway.catalog.keys():
            raise GatewayError("Select available tool IDs before running a workflow.")
        if len({tool_id.split("/", 1)[0] for tool_id in allowed}) != 1:
            raise GatewayError("A workflow may use one connector.")
        node = which("node")
        if node is None:
            raise GatewayError("Node.js 22 or later is required to run workflows.")
        try:
            async with asyncio.timeout(self.timeout), self.slots:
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
                try:
                    return await self._exchange(process, code, allowed)
                finally:
                    if process.returncode is None:
                        try:
                            process.kill()
                        except ProcessLookupError:
                            pass
                    await process.wait()
        except TimeoutError:
            raise GatewayError("Workflow exceeded its deadline.") from None
        except (OSError, ValueError):
            raise GatewayError("The workflow worker failed.") from None

    async def _exchange(self, process, code: str, allowed: frozenset[str]) -> object:
        async def send(message: dict) -> None:
            process.stdin.write(json.dumps(message, allow_nan=False).encode() + b"\n")
            await process.stdin.drain()

        await send({"code": code, "timeout_ms": int(self.timeout * 1000)})
        remaining = MAX_CALLS
        for _ in range(MAX_CALLS + 1):
            raw = await process.stdout.readline()
            if not raw:
                break
            message = json.loads(raw)
            if message["kind"] == "result":
                payload = message["payload"]
                if len(payload.encode()) > MAX_OUTPUT:
                    break
                return json.loads(payload)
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
            except (GatewayError, ValueError) as exc:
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
            return {"ok": False, "error": "The upstream tool rejected the request."}
        return {"ok": True, "result": result}

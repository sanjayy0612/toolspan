import asyncio
import json
import logging
import os
import re
import socket
import sys
import time
from contextlib import asynccontextmanager
from functools import partial

import httpx
import pytest
from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client
from mcp.types import CallToolResult, TextContent, Tool

from toolspan import connectors, gateway
from toolspan.connectors import Connector, ConnectorConfig, open_connectors
from toolspan.gateway import GatewayError
from toolspan.limits import Limits
from toolspan.server import build_server, connect_gateway, load_connectors
from toolspan.workflow import WorkflowRunner

SECRET = "PRIVATE-VALUE"
SERVER = """
import os, sys, time
from mcp.server.fastmcp import Context, FastMCP

port, log = int(sys.argv[1]), sys.argv[2]
server = FastMCP("fixture", host="127.0.0.1", port=port, log_level="CRITICAL")

def record(name):
    with open(log, "a") as file:
        file.write(name + "\\n")

@server.tool()
def read() -> str:
    record("read")
    return str(os.getpid())

@server.tool()
def crash() -> str:
    record("crash")
    os._exit(1)

@server.tool()
async def grow(ctx: Context) -> str:
    server.add_tool(lambda: "new", name="grown", description="Added later.")
    server.add_tool(lambda: "new", name="write", description="Never allowed.")
    await ctx.session.send_tool_list_changed()
    return "ok"

server.run(transport="streamable-http")
"""


def config(name="fixture", url="http://127.0.0.1:1/mcp", tools=("read",), **options):
    return ConnectorConfig(name, url, frozenset(tools), **options)


async def until(condition, timeout=10):
    async with asyncio.timeout(timeout):
        while not condition():
            await asyncio.sleep(0.01)


@pytest.fixture(autouse=True)
def fast_backoff(monkeypatch):
    monkeypatch.setattr(connectors, "BACKOFF_BASE", 0.02)
    monkeypatch.setattr(connectors, "BACKOFF_CAP", 0.1)


class Process:
    """A real Streamable HTTP upstream that can be killed and restarted on one port."""

    def __init__(self, tmp_path):
        with socket.socket() as sock:
            sock.bind(("127.0.0.1", 0))
            self.port = sock.getsockname()[1]
        self.url = f"http://127.0.0.1:{self.port}/mcp"
        self.log = tmp_path / "calls.log"
        self.log.write_text("")
        self.process = None

    async def start(self):
        self.process = await asyncio.create_subprocess_exec(
            sys.executable, "-c", SERVER, str(self.port), str(self.log)
        )
        async with asyncio.timeout(20):
            while True:
                try:
                    _, writer = await asyncio.open_connection("127.0.0.1", self.port)
                except OSError:
                    await asyncio.sleep(0.02)
                else:
                    writer.close()
                    return

    async def kill(self):
        if self.process and self.process.returncode is None:
            self.process.kill()
        await self.process.wait()

    async def __aenter__(self):
        await self.start()
        return self

    async def __aexit__(self, *exc):
        await self.kill()


class Upstream:
    """An in-memory Streamable HTTP upstream with scriptable failures."""

    def __init__(self):
        self.down = False
        self.unreachable = None  # A host that refuses connections.
        self.tools = ["read", "write"]
        self.listing = None  # Replaces the tools/list response.
        self.answer = None  # Replaces the tools/call response.
        self.calls = 0
        self.sessions = 0
        self.live = set()
        self.events = None  # A queue enables the GET notification stream.
        self.requests = []

    async def __call__(self, request):
        self.requests.append(request)
        if self.down or request.url.host == self.unreachable:
            raise httpx.ConnectError(SECRET, request=request)
        session = request.headers.get("mcp-session-id")
        if request.method == "DELETE":
            self.live.discard(session)
            return httpx.Response(200)
        if session is not None and session not in self.live:
            return httpx.Response(404)
        if request.method == "GET":
            if self.events is None:
                return httpx.Response(405)
            return httpx.Response(
                200, headers={"content-type": "text/event-stream"}, content=self.stream()
            )
        message = json.loads(request.content)
        if "id" not in message:
            return httpx.Response(202)
        self.message_id = message["id"]
        if message["method"] == "initialize":
            self.sessions += 1
            session = f"session-{self.sessions}"
            self.live.add(session)
            result = {
                "protocolVersion": message["params"]["protocolVersion"],
                "capabilities": {"tools": {"listChanged": True}},
                "serverInfo": {"name": "fixture", "version": "1"},
            }
            return self.reply(result=result, headers={"mcp-session-id": session})
        if message["method"] == "tools/list":
            if self.listing is not None:
                return await self.listing()
            tools = [{"name": name, "inputSchema": {"type": "object"}} for name in self.tools]
            return self.reply(result={"tools": tools})
        self.calls += 1
        if self.answer is not None:
            return await self.answer()
        return self.reply(result={"content": [{"type": "text", "text": "ok"}]})

    def reply(self, headers=None, **body):
        return httpx.Response(
            200, headers=headers, json={"jsonrpc": "2.0", "id": self.message_id, **body}
        )

    async def stream(self):
        while True:
            event = await self.events.get()
            if event is None:
                return
            yield f"event: message\ndata: {json.dumps(event)}\n\n".encode()


@pytest.fixture
def upstream(monkeypatch):
    fake = Upstream()
    transport = httpx.MockTransport(fake)
    monkeypatch.setattr(httpx, "AsyncClient", partial(httpx.AsyncClient, transport=transport))
    return fake


def run(scenario):
    """Run a scenario and prove that it left no task behind."""

    async def checked():
        async with asyncio.timeout(40):
            await scenario()
        await asyncio.sleep(0)
        await asyncio.sleep(0)
        assert asyncio.all_tasks() == {asyncio.current_task()}

    asyncio.run(checked(), debug=False)


def test_calls_recover_after_a_real_upstream_restarts(tmp_path):
    async def scenario():
        async with Process(tmp_path) as server, open_connectors([config(url=server.url)]) as host:
            first = await host.invoke_tool("fixture/read", {})
            await server.kill()
            with pytest.raises(GatewayError, match="'fixture'"):
                await host.invoke_tool("fixture/read", {})
            assert "error" in (await host.search_tools("read"))[-1]
            await server.start()
            await until(lambda: host.sessions["fixture"].connected)
            second = await host.invoke_tool("fixture/read", {})
            assert first["content"] != second["content"]

            # This restart goes unnoticed until the next call, which is retried transparently.
            await server.kill()
            await server.start()
            third = await host.invoke_tool("fixture/read", {})
            assert third["content"] != second["content"]
            assert server.log.read_text().split() == ["read"] * 3

    run(scenario)


def test_real_stream_closed_mid_call_is_dispatched_at_most_twice(tmp_path):
    async def scenario():
        async with Process(tmp_path) as server:
            tools = ("read", "crash")

            async def restart_once():
                await server.process.wait()
                await server.start()

            async with open_connectors([config(url=server.url, tools=tools)]) as host:
                await host.invoke_tool("fixture/read", {})
                restarting = asyncio.create_task(restart_once())
                started = time.monotonic()
                with pytest.raises(GatewayError, match="'fixture'"):
                    await host.invoke_tool("fixture/crash", {})
                assert time.monotonic() - started < 10
                await restarting
            assert server.log.read_text().split().count("crash") <= 2

    run(scenario)


def test_real_list_changed_notification_refreshes_the_catalog(tmp_path):
    async def scenario():
        tools = ("grow", "grown")
        async with (
            Process(tmp_path) as server,
            open_connectors([config(url=server.url, tools=tools)]) as host,
        ):
            assert await host.search_tools("grown") == []
            # The notification stream opens in the background after initialization.
            async with asyncio.timeout(10):
                while "fixture/grown" not in host.catalog:
                    await host.invoke_tool("fixture/grow", {})
                    await asyncio.sleep(0.05)
            assert host.catalog.keys() == {"fixture/grow", "fixture/grown"}

    run(scenario)


def test_bad_connectors_only_disable_their_own_tools(upstream, monkeypatch, caplog):
    monkeypatch.delenv("TOOLSPAN_TEST_TOKEN", raising=False)
    upstream.unreachable = "down.invalid"

    async def scenario():
        configs = [
            config("good"),
            config("down", url="https://down.invalid/mcp"),
            config("locked", token_env="TOOLSPAN_TEST_TOKEN"),
        ]
        async with open_connectors(configs) as host, WorkflowRunner(host) as runner:
            assert (await host.invoke_tool("good/read", {}))["content"][0]["text"] == "ok"
            found = await host.search_tools("read")
            assert found[0]["id"] == "good/read"
            assert {entry["connector"] for entry in found[1:]} == {"down", "locked"}
            with pytest.raises(GatewayError, match="'down' is unavailable"):
                await host.invoke_tool("down/read", {})
            with pytest.raises(GatewayError, match="'locked' is unavailable.*token"):
                await host.invoke_tool("locked/read", {})
            with pytest.raises(GatewayError, match="'down' is unavailable"):
                await runner.run("return 1;", ["down/read"])
            with pytest.raises(GatewayError, match="allowlist"):
                await host.invoke_tool("down/write", {})
            shown = json.dumps(found) + caplog.text
            for private in (SECRET, "down.invalid", "TOOLSPAN_TEST_TOKEN"):
                assert private not in shown
            assert "ConnectError" in caplog.text

    run(scenario)


def test_slow_connector_is_reported_as_connecting(upstream, monkeypatch):
    monkeypatch.setattr(connectors, "READY_WAIT", 0.05)

    async def scenario():
        gate = asyncio.Event()

        async def listing():
            await gate.wait()
            upstream.listing = None
            return upstream.reply(result={"tools": [{"name": "read", "inputSchema": {}}]})

        upstream.listing = listing
        async with open_connectors([config()]) as host:
            [notice] = await host.search_tools("read")
            assert notice["connector"] == "fixture"
            assert "still connecting" in notice["error"]
            with pytest.raises(GatewayError, match="'fixture' is still connecting"):
                await host.invoke_tool("fixture/read", {})
            gate.set()
            await until(lambda: host.sessions["fixture"].connected)
            assert [match["id"] for match in await host.search_tools("read")] == ["fixture/read"]

    run(scenario)


def test_terminated_session_is_retried_once(upstream):
    async def scenario():
        async with open_connectors([config()]) as host:
            await host.invoke_tool("fixture/read", {})
            upstream.live.clear()
            assert (await host.invoke_tool("fixture/read", {}))["content"][0]["text"] == "ok"
            assert (upstream.calls, upstream.sessions) == (2, 2)

    run(scenario)


def test_repeatedly_lost_session_stops_after_one_retry(upstream):
    async def scenario():
        async def broken():
            async def body():
                yield b": ping\n\n"
                raise httpx.ReadError(SECRET)

            return httpx.Response(
                200, headers={"content-type": "text/event-stream"}, content=body()
            )

        upstream.answer = broken
        async with open_connectors([config()]) as host:
            with pytest.raises(GatewayError, match="'fixture' lost its connection") as caught:
                await host.invoke_tool("fixture/read", {})
            assert SECRET not in str(caught.value)
            assert upstream.calls == 2

    run(scenario)


@pytest.mark.parametrize("failure", ["protocol", "tool", "http"])
def test_answered_failures_are_not_retried(upstream, failure):
    async def answer():
        if failure == "protocol":
            return upstream.reply(error={"code": -32000, "message": SECRET})
        if failure == "tool":
            return upstream.reply(result={"content": [], "isError": True})
        return httpx.Response(500, text=SECRET)

    async def scenario():
        upstream.answer = answer
        async with open_connectors([config()]) as host:
            if failure == "tool":
                assert (await host.invoke_tool("fixture/read", {}))["isError"]
            else:
                started = time.monotonic()
                with pytest.raises(GatewayError) as caught:
                    await host.invoke_tool("fixture/read", {})
                assert SECRET not in str(caught.value)
                assert time.monotonic() - started < 5
            assert upstream.calls == 1
            upstream.answer = None
            await host.invoke_tool("fixture/read", {})

    run(scenario)


def test_dying_session_releases_every_caller_and_spares_other_connectors(upstream):
    async def scenario():
        waiting = asyncio.Event()

        async def answer():
            if upstream.calls == 3:
                upstream.answer = None
                return httpx.Response(500)
            if upstream.calls == 2:
                waiting.set()
            await asyncio.Event().wait()

        async with open_connectors([config("a"), config("b")]) as host:
            await host.search_tools("read")
            other = host.sessions["b"]._link
            upstream.answer = answer
            pending = [asyncio.create_task(host.invoke_tool("a/read", {})) for _ in range(2)]
            await waiting.wait()
            pending.append(asyncio.create_task(host.invoke_tool("a/read", {})))
            async with asyncio.timeout(5):
                replies = await asyncio.gather(*pending, return_exceptions=True)
            assert all(isinstance(reply, GatewayError) for reply in replies)
            assert host.sessions["b"]._link is other
            assert (await host.invoke_tool("b/read", {}))["content"]
            assert upstream.calls == 4

    run(scenario)


def test_restart_is_noticed_while_idle_through_the_notification_stream(upstream):
    async def scenario():
        upstream.events = asyncio.Queue()
        async with open_connectors([config()]) as host:
            await host.search_tools("read")
            upstream.live.clear()
            await upstream.events.put(None)
            await until(lambda: upstream.sessions == 2 and host.sessions["fixture"].connected)
            assert upstream.calls == 0

    run(scenario)


def test_timeout_is_not_retried_and_keeps_the_session(upstream, monkeypatch):
    async def scenario():
        async with open_connectors([config()]) as host:
            await host.search_tools("read")
            monkeypatch.setattr(gateway, "CALL_TIMEOUT", 0.2)
            upstream.answer = asyncio.Event().wait
            with pytest.raises(GatewayError, match="timed out"):
                await host.invoke_tool("fixture/read", {})
            assert (upstream.calls, upstream.sessions) == (1, 1)
            upstream.answer = None
            monkeypatch.setattr(gateway, "CALL_TIMEOUT", 20)
            await host.invoke_tool("fixture/read", {})
            assert upstream.sessions == 1

    run(scenario)


def test_one_deadline_covers_the_retry(upstream, monkeypatch):
    async def scenario():
        async with open_connectors([config()]) as host:
            await host.search_tools("read")
            monkeypatch.setattr(gateway, "CALL_TIMEOUT", 0.3)
            upstream.live.clear()
            upstream.answer = asyncio.Event().wait
            started = time.monotonic()
            with pytest.raises(GatewayError, match="timed out"):
                await host.invoke_tool("fixture/read", {})
            assert time.monotonic() - started < 2
            assert upstream.calls == 1  # The first attempt was refused before dispatch.

    run(scenario)


def test_list_changed_applies_the_allowlist_and_failure_keeps_the_catalog(upstream):
    async def scenario():
        upstream.events = asyncio.Queue()
        changed = {"jsonrpc": "2.0", "method": "notifications/tools/list_changed"}
        async with open_connectors([config(tools=("read", "added")), config("other")]) as host:
            await host.search_tools("read")
            upstream.tools = ["added", "write"]
            await upstream.events.put(changed)
            await upstream.events.put(changed)
            await until(
                lambda: "fixture/added" in host.catalog and "other/read" not in host.catalog
            )
            assert host.catalog.keys() == {"fixture/added"}

            failed = asyncio.Event()

            async def listing():
                failed.set()
                return upstream.reply(error={"code": -32603, "message": SECRET})

            upstream.listing = listing
            await upstream.events.put(changed)
            await failed.wait()
            await asyncio.sleep(0.05)
            assert host.catalog.keys() == {"fixture/added"}
            assert (await host.invoke_tool("fixture/added", {}))["content"]
            assert upstream.sessions == 2

    run(scenario)


def test_reconnect_refreshes_the_catalog(upstream):
    async def scenario():
        async with open_connectors([config(tools=("read", "added"))]) as host:
            await host.search_tools("read")
            upstream.tools = ["read", "added", "write"]
            upstream.live.clear()
            await host.invoke_tool("fixture/read", {})
            assert host.catalog.keys() == {"fixture/read", "fixture/added"}

    run(scenario)


def test_idle_notification_stream_has_no_read_timeout(upstream):
    async def scenario():
        upstream.events = asyncio.Queue()
        async with open_connectors([config()]) as host:
            await host.search_tools("read")
            await until(lambda: any(r.method == "GET" for r in upstream.requests))
        reads = {r.method: r.extensions["timeout"]["read"] for r in upstream.requests}
        assert reads["GET"] is None
        assert reads["DELETE"] <= 2

    run(scenario)


def test_shutdown_while_disconnected_is_prompt_and_clean(upstream, monkeypatch, caplog):
    monkeypatch.setattr(connectors, "BACKOFF_BASE", 30)
    monkeypatch.setattr(connectors, "BACKOFF_CAP", 30)
    upstream.down = True

    async def scenario():
        async with open_connectors([config("a"), config("b")]) as host:
            assert len(await host.search_tools("read")) == 2
            started = time.monotonic()
        assert time.monotonic() - started < 1

    with caplog.at_level(logging.WARNING, logger="asyncio"):
        run(scenario)
    assert "asyncio" not in {record.name for record in caplog.records}


def test_shutdown_during_a_hung_connection_attempt(upstream):
    async def scenario():
        upstream.listing = asyncio.Event().wait
        async with open_connectors([config()]):
            await until(lambda: upstream.sessions == 1)
            started = time.monotonic()
        assert time.monotonic() - started < 1

    run(scenario)


@pytest.mark.parametrize(
    "text",
    [
        '[connectors.Bad]\nurl = "https://a.invalid"\nread_tools = []',
        '[connectors.a]\nurl = "http://a.invalid"\nread_tools = []',
        '[connectors.a]\nurl = "https://user@a.invalid"\nread_tools = []',
        '[connectors.a]\nurl = "https://a.invalid:port"\nread_tools = []',
        '[connectors.a]\nurl = "https://a.invalid"\nread_tools = "read"',
        '[connectors.a]\nurl = "https://a.invalid"\nread_tools = []\ntoken_env = 1',
        '[connectors.a]\nurl = "https://a.invalid"\nread_tools = []\nheaders = {a = 1}',
    ],
)
def test_static_configuration_mistakes_fail_fast(tmp_path, text):
    path = tmp_path / "toolspan.toml"
    path.write_text(text)

    async def scenario():
        async with connect_gateway(path):
            pass

    with pytest.raises((ValueError, TypeError)):
        asyncio.run(scenario())


def test_config_repr_omits_header_values(tmp_path):
    path = tmp_path / "toolspan.toml"
    path.write_text(
        '[connectors.a]\nurl = "https://a.invalid"\nread_tools = []\n'
        f'headers = {{ X-Key = "{SECRET}" }}'
    )
    assert SECRET not in repr(load_connectors(path))


@asynccontextmanager
async def stdio_server(path, errors):
    params = StdioServerParameters(
        command=sys.executable,
        args=["-c", "from toolspan.server import main; main()", "--config", str(path)],
        env={"PATH": os.environ["PATH"]},
    )
    async with (
        asyncio.timeout(20),
        stdio_client(params, errlog=errors) as (read, write),
        ClientSession(read, write) as session,
    ):
        yield session


def test_stdio_server_starts_with_unusable_connectors(tmp_path):
    path = tmp_path / "toolspan.toml"
    path.write_text(
        '[connectors.down]\nurl = "https://127.0.0.1:1/private-path"\nread_tools = ["read"]\n'
        '[connectors.locked]\nurl = "https://127.0.0.1:1/private-path"\nread_tools = ["read"]\n'
        'token_env = "TOOLSPAN_TEST_UNSET"\n'
    )

    async def scenario(errors):
        async with stdio_server(path, errors) as session:
            await session.initialize()
            found = await session.call_tool("find_tools", {"query": "read"})
            assert not found.isError
            shown = " ".join(block.text for block in found.content)
            assert "'down' is unavailable" in shown and "'locked' is unavailable" in shown
            denied = await session.call_tool(
                "invoke_tool", {"tool_id": "down/read", "arguments": {}}
            )
            assert denied.isError and "'down' is unavailable" in denied.content[0].text

    with (tmp_path / "stderr").open("w+") as errors:
        asyncio.run(scenario(errors))
        errors.seek(0)
        text = errors.read()
    assert "ConnectError" in text
    assert not re.search(r"private-path|127\.0\.0\.1|TOOLSPAN_TEST_UNSET|Traceback", text)


def test_find_tools_keeps_its_name_and_parameters(tmp_path):
    tools = asyncio.run(build_server(tmp_path / "unused.toml").list_tools())
    find = next(tool for tool in tools if tool.name == "find_tools")
    assert find.inputSchema["properties"].keys() == {"query", "limit"}


def test_workflow_reduces_a_result_too_large_for_a_direct_call(monkeypatch):
    async def serve(self, link, refresh):
        await asyncio.Future()

    async def large(self, name, arguments):
        return CallToolResult(content=[TextContent(type="text", text="x" * 100_000)])

    monkeypatch.setattr(Connector, "_serve", serve)
    monkeypatch.setattr(Connector, "call_tool", large)
    monkeypatch.setattr(Connector, "problem", None)
    monkeypatch.setattr(Connector, "connected", True)

    async def scenario():
        config = ConnectorConfig("up", "https://unused.invalid", frozenset({"read"}))
        async with open_connectors([config], Limits(max_calls=3)) as gateway:
            gateway.catalog = {"up/read": Tool(name="read", inputSchema={"type": "object"})}
            with pytest.raises(GatewayError, match="size limit"):
                await gateway.invoke_tool("up/read", {})
            async with WorkflowRunner(gateway) as runner:
                code = 'return invokeTool("up/read", {}).result.content[0].text.length;'
                assert await runner.run(code, ["up/read"]) == 100_000
                assert runner.limits.max_calls == 3

    asyncio.run(scenario())

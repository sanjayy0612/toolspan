"""Supervised upstream sessions for the standalone gateway."""

import asyncio
import logging
import os
import random
import re
from collections.abc import AsyncIterator, Awaitable, Callable, Iterable
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from functools import partial

import anyio
import httpx
from mcp import ClientSession, McpError
from mcp.client.streamable_http import streamable_http_client
from mcp.types import (
    CONNECTION_CLOSED,
    CallToolResult,
    ListToolsResult,
    ServerNotification,
    ToolListChangedNotification,
)

from toolspan import gateway
from toolspan.gateway import Gateway, GatewayError
from toolspan.limits import Limits

logger = logging.getLogger(__name__)
CONNECT_TIMEOUT = 20
READY_WAIT = 3  # How long a request waits for a connection attempt that is in progress.
BACKOFF_BASE = 0.25
BACKOFF_CAP = 30
STABLE_AFTER = 10  # A session that lasts this long resets the backoff.
CLOSE_TIMEOUT = 2
EVENT_ID = re.compile(rb"(?:^|[\r\n])id:")


@dataclass(frozen=True)
class ConnectorConfig:
    name: str
    url: str = field(repr=False)
    read_tools: frozenset[str]
    headers: dict[str, str] = field(default_factory=dict, repr=False)
    token_env: str | None = None


class MissingToken(Exception):
    pass


class SessionLost(Exception):
    def __init__(self, retryable: bool) -> None:
        self.retryable = retryable


class ReplyStream(httpx.AsyncByteStream):
    """Report an event stream that ends before the SDK has read its answer.

    The SDK closes the stream once it has the answer, and otherwise waits forever. It resumes
    a stream that carried an event ID by itself, so that case is left alone.
    """

    def __init__(self, stream: httpx.AsyncByteStream, on_break: Callable[[], None]) -> None:
        self.stream = stream
        self.on_break = on_break

    async def __aiter__(self) -> AsyncIterator[bytes]:
        resumable = False
        try:
            async for chunk in self.stream:
                resumable = resumable or EVENT_ID.search(chunk) is not None
                yield chunk
        except httpx.TransportError:
            if not resumable:
                self.on_break()
            raise
        if not resumable:
            self.on_break()

    async def aclose(self) -> None:
        await self.stream.aclose()


class Link:
    """One session and the signal that it is gone."""

    def __init__(self) -> None:
        self.session: ClientSession | None = None
        self.lost: asyncio.Future[bool] = asyncio.get_running_loop().create_future()
        self.wake = asyncio.Event()
        self.listening = False
        self.ready = False

    def lose(self, retryable: bool = True) -> None:
        if not self.lost.done():
            self.lost.set_result(retryable)
        self.wake.set()

    async def run[T](self, request: Awaitable[T]) -> T:
        """Await a session request, but never outlive the session.

        The SDK does not wake pending requests when its transport fails.
        """
        task = asyncio.ensure_future(request)
        # Retrieve an exception that arrives after the caller stopped listening.
        task.add_done_callback(lambda done: done.cancelled() or done.exception())
        try:
            await asyncio.wait({task, self.lost}, return_when=asyncio.FIRST_COMPLETED)
            if not task.done():
                raise SessionLost(self.lost.result())
            try:
                return task.result()
            except Exception as exc:
                if not session_gone(exc):
                    raise
                self.lose()
                raise SessionLost(self.lost.result()) from None
        finally:
            task.cancel()

    async def on_message(self, message: object) -> None:
        # This runs inside the SDK's receive loop, so it must not send a request itself.
        if isinstance(message, ServerNotification) and isinstance(
            message.root, ToolListChangedNotification
        ):
            self.wake.set()

    async def on_request(self, request: httpx.Request) -> None:
        if request.method == "GET":
            # Notifications can be hours apart. The SDK stops listening after two read timeouts.
            request.extensions["timeout"]["read"] = None
        elif request.method == "DELETE":
            request.extensions["timeout"] = httpx.Timeout(CLOSE_TIMEOUT).as_dict()

    async def on_response(self, response: httpx.Response) -> None:
        if response.request.method == "GET":
            # A 404 only means a lost session if this endpoint supports listening at all.
            if response.status_code == 404 and self.listening:
                self.lose()
            self.listening = self.listening or response.is_success
        elif response.is_success and response.headers.get("content-type", "").startswith(
            "text/event-stream"
        ):
            response.stream = ReplyStream(response.stream, self.lose)


def session_gone(exc: Exception) -> bool:
    """Recognize the errors the SDK raises for a terminated session or a closed stream."""
    if isinstance(exc, McpError):
        return (exc.error.code, exc.error.message) in (
            (32600, "Session terminated"),
            (CONNECTION_CLOSED, "Connection closed"),
        )
    return isinstance(exc, anyio.ClosedResourceError | anyio.BrokenResourceError)


def causes(exc: BaseException) -> list[BaseException]:
    if isinstance(exc, BaseExceptionGroup):
        return [cause for nested in exc.exceptions for cause in causes(nested)]
    return [exc]


class Connector:
    """Keep one upstream session alive and expose it as a ToolConnection.

    A single task runs `supervise`, because the SDK's contexts must be entered and exited in
    the same task. Requests run in their callers' tasks and only borrow the current link.
    """

    def __init__(self, config: ConnectorConfig) -> None:
        self.config = config
        self._link: Link | None = None
        # Set once the current connection attempt has either succeeded or failed.
        self._settled = asyncio.Event()
        self._failure = ""

    @property
    def connected(self) -> bool:
        return self._link is not None and not self._link.lost.done()

    @property
    def problem(self) -> str | None:
        """Describe an unusable connector without exposing its configuration."""
        if self.connected:
            return None
        name = self.config.name
        if self._failure:
            return f"Connector '{name}' is unavailable. {self._failure}"
        return f"Connector '{name}' is still connecting. Try again shortly."

    async def settle(self) -> None:
        """Wait briefly for a connection attempt that is in progress."""
        if not self.connected and not self._failure:
            try:
                async with asyncio.timeout(READY_WAIT):
                    await self._settled.wait()
            except TimeoutError:
                pass

    async def list_tools(self, cursor: str | None = None) -> ListToolsResult:
        return await self._request(lambda session: session.list_tools(cursor=cursor))

    async def call_tool(self, name: str, arguments: dict) -> CallToolResult:
        return await self._request(lambda session: session.call_tool(name, arguments))

    async def _request[T](self, send: Callable[[ClientSession], Awaitable[T]]) -> T:
        # Retry once, and only when the session is known to be lost. The upstream may already
        # have run the first attempt. That is safe because operators allowlist read-only tools.
        # Writes would need idempotency rules before they could take this path.
        for retries_left in (1, 0):
            await self.settle()
            if problem := self.problem:
                raise GatewayError(problem)
            link = self._link
            try:
                return await link.run(send(link.session))
            except SessionLost as lost:
                # The supervisor may not have run yet, so make the next pass wait for it.
                self._withdraw(link)
                if not (retries_left and lost.retryable):
                    break
        raise GatewayError(f"Connector '{self.config.name}' lost its connection during the call.")

    def _withdraw(self, link: Link) -> None:
        if self._link is link:
            self._link = None
            self._failure = ""
            self._settled.clear()

    def _fail(self, message: str) -> None:
        self._failure = message
        self._settled.set()

    async def supervise(self, refresh: Callable[[ClientSession], Awaitable[None]]) -> None:
        loop = asyncio.get_running_loop()
        failures = 0
        while True:
            link = Link()
            started = loop.time()
            reason = "SessionLost"
            retryable = True
            try:
                await self._serve(link, refresh)
            except MissingToken:
                # The environment of a running process does not change, so retrying cannot help.
                logger.warning("Connector %s has no token configured.", self.config.name)
                self._fail("Its configured token is not set.")
                return
            except Exception as exc:  # noqa: BLE001
                # Transport errors can carry endpoints and response data. Log only the types.
                found = causes(exc)
                reason = ", ".join(sorted({type(cause).__name__ for cause in found}))
                # The upstream answered a request with an HTTP error, so do not repeat it.
                retryable = not any(isinstance(c, httpx.HTTPStatusError) for c in found)
            finally:
                link.lose(retryable)
            logger.warning("Connector %s disconnected: %s", self.config.name, reason)
            if not link.ready:
                self._fail("Toolspan is retrying the connection.")
            elif loop.time() - started > STABLE_AFTER:
                failures = 0
            delay = min(BACKOFF_CAP, BACKOFF_BASE * 2 ** min(failures, 16))
            failures += 1
            await asyncio.sleep(delay * random.uniform(0.5, 1))

    async def _serve(self, link: Link, refresh: Callable[[ClientSession], Awaitable[None]]) -> None:
        """Connect, then refresh the catalog on request until the session is lost."""
        config = self.config
        headers = dict(config.headers)
        if config.token_env:
            token = os.environ.get(config.token_env)
            if not token:
                raise MissingToken
            headers["Authorization"] = f"Bearer {token}"
        async with (
            httpx.AsyncClient(
                headers=headers,
                # A call that hits its own deadline leaves its request behind. A long read
                # timeout keeps that request from ending the session for other callers.
                timeout=httpx.Timeout(20, read=300),
                event_hooks={"request": [link.on_request], "response": [link.on_response]},
            ) as http,
            streamable_http_client(config.url, http_client=http) as (read, write, _),
            ClientSession(read, write, message_handler=link.on_message) as session,
        ):
            with anyio.fail_after(CONNECT_TIMEOUT):
                await link.run(session.initialize())
                link.wake.clear()
                await link.run(refresh(session))
            link.session = session
            link.ready = True
            self._link = link
            self._failure = ""
            self._settled.set()
            try:
                while True:
                    await link.wake.wait()
                    link.wake.clear()
                    if link.lost.done():
                        return
                    try:
                        with anyio.fail_after(CONNECT_TIMEOUT):
                            await link.run(refresh(session))
                    except SessionLost:
                        raise
                    except Exception as exc:  # noqa: BLE001
                        logger.warning(
                            "Connector %s kept its previous catalog: %s",
                            config.name,
                            type(exc).__name__,
                        )
            finally:
                # Stop new requests at once. Closing the transport below can take a moment.
                self._withdraw(link)


class ConnectorGateway(Gateway):
    """A gateway whose connectors come and go independently."""

    sessions: dict[str, Connector]

    async def search_tools(self, query: str, limit: int = 5) -> list[dict]:
        """Search like find_tools, then add one entry for each unusable connector."""
        await asyncio.gather(*(connector.settle() for connector in self.sessions.values()))
        problems = [
            {"connector": name, "error": problem}
            for name, connector in self.sessions.items()
            if (problem := connector.problem)
        ]
        return self.find_tools(query, limit) + problems

    async def prepare(self, tool_ids: Iterable[str]) -> None:
        for tool_id in tool_ids:
            name, _, tool = tool_id.partition("/")
            if tool in self.allowlists.get(name, ()):
                await self.sessions[name].settle()
                if problem := self.sessions[name].problem:
                    raise GatewayError(problem)

    async def invoke_tool(
        self, tool_id: str, arguments: dict, *, max_result_bytes: int | None = None
    ) -> dict:
        # One deadline covers waiting for the connection, the call and its possible retry.
        try:
            async with asyncio.timeout(gateway.CALL_TIMEOUT):
                await self.prepare([tool_id])
                return await super().invoke_tool(
                    tool_id, arguments, max_result_bytes=max_result_bytes
                )
        except TimeoutError:
            raise GatewayError("The upstream call timed out.") from None


@asynccontextmanager
async def open_connectors(
    configs: Iterable[ConnectorConfig], limits: Limits | None = None
) -> AsyncIterator[ConnectorGateway]:
    """Start every connector in the background and yield without waiting for any of them."""
    connectors = {config.name: Connector(config) for config in configs}
    host = ConnectorGateway(
        connectors,
        {name: connector.config.read_tools for name, connector in connectors.items()},
        limits,
    )
    tasks = [
        asyncio.create_task(connector.supervise(partial(host.refresh, name)))
        for name, connector in connectors.items()
    ]
    try:
        yield host
    finally:
        with anyio.CancelScope(shield=True):
            # Repeat, because a transport that fails at the same moment can absorb a cancellation.
            while pending := [task for task in tasks if not task.done()]:
                for task in pending:
                    task.cancel()
                await asyncio.wait(pending, timeout=CLOSE_TIMEOUT)

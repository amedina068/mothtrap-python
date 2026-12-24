"""ASGI middleware for Starlette, FastAPI and other ASGI apps.

Each HTTP or WebSocket connection gets its own scope. The middleware
captures the exceptions that the app raises, then raises them again. It also
captures an exception that the app answers with the status 500. When the
server stops, it sends the queued events before the process ends.

    from mothtrap.integrations.asgi import MothtrapASGIMiddleware

    # Starlette and FastAPI. Add it last, so that it is around the other middleware.
    app.add_middleware(MothtrapASGIMiddleware)
    app = MothtrapASGIMiddleware(app)            # any other ASGI app

With Starlette and FastAPI, the event gets the route template as the
transaction, for example ``GET /items/{item_id}``.
"""

from __future__ import annotations

import asyncio
import sys
import threading
from collections.abc import Awaitable, Callable, MutableMapping
from typing import Any

from mothtrap import _request
from mothtrap.scope import isolation_scope

Scope = MutableMapping[str, Any]
Message = MutableMapping[str, Any]
Receive = Callable[[], Awaitable[Message]]
Send = Callable[[Message], Awaitable[None]]
ASGIApp = Callable[[Scope, Receive, Send], Awaitable[None]]


def _client() -> Any:
    from mothtrap.api import get_client

    return get_client()


class _BodyRecorder:
    """Keeps a copy of the request body that the app reads, up to a limit."""

    def __init__(self, receive: Receive, limit: int) -> None:
        self._receive = receive
        self._limit = limit
        self.chunks: list[bytes] = []
        self.size = 0
        self.complete = False
        self.too_large = False

    async def __call__(self) -> Message:
        message = await self._receive()
        if message.get("type") == "http.request":
            data = message.get("body") or b""
            if not self.too_large:
                self.size += len(data)
                if self.size > self._limit:
                    self.too_large = True
                    self.chunks = []
                else:
                    self.chunks.append(bytes(data))
            if not message.get("more_body", False):
                self.complete = True
        return message

    def read(self, limit: int) -> bytes | None:
        """The body that the app read. None when the app did not read all of it."""
        if self.too_large:
            # More bytes than the limit tell the body policy "too_large".
            return b"\0" * limit
        if not self.complete:
            return None
        return b"".join(self.chunks)


class MothtrapASGIMiddleware:
    """Captures the exceptions of an ASGI app, with one scope for each connection."""

    def __init__(self, app: ASGIApp) -> None:
        self.app = app
        client = _client()
        if client is not None:
            client.add_integration("asgi")

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope.get("type") == "lifespan":
            await self.app(scope, receive, _flush_at_shutdown(send))
            return
        if scope.get("type") not in ("http", "websocket"):
            await self.app(scope, receive, send)
            return
        client = _client()
        recorder: _BodyRecorder | None = None
        policy = client.options.request_body if client is not None else "never"
        if policy != "never" and scope["type"] == "http":
            limit = _request.SMALL_BODY if policy == "small" else _request.LARGE_BODY
            recorder = _BodyRecorder(receive, limit)
            receive = recorder
        before = sys.exc_info()[1]
        with isolation_scope() as current:
            current.set_request_factory(_factory(scope, recorder))

            async def watch(message: Message) -> None:
                # An exception handler of Starlette sends its answer in its except block.
                if message.get("type") == "http.response.start" and message.get("status") == 500:
                    error = sys.exc_info()[1]
                    if error is not None and error is not before:
                        _capture(error, scope, current, handled=True)
                await send(message)

            try:
                await self.app(scope, receive, watch)
            except BaseException as error:
                _capture(error, scope, current, handled=False)
                raise


def _capture(error: BaseException, scope: Scope, current: Any, handled: bool) -> None:
    client = _client()
    if client is None or _is_normal_end(error):
        return
    try:
        transaction = _transaction(scope)
        if transaction:
            current.set_transaction(transaction)
    except Exception:
        pass
    client.capture_exception(error, mechanism={"type": "asgi", "handled": handled})


def _is_normal_end(error: BaseException) -> bool:
    """True when the client closed the connection, or when the server stops."""
    if isinstance(error, (KeyboardInterrupt, SystemExit, GeneratorExit, asyncio.CancelledError)):
        return True
    for module, name in (
        ("starlette.websockets", "WebSocketDisconnect"),
        ("starlette.requests", "ClientDisconnect"),
    ):
        found = getattr(sys.modules.get(module), name, None)
        if found is not None and isinstance(error, found):
            return True
    return False


def _flush_at_shutdown(send: Send) -> Send:
    """Sends the queued events before the app tells the server that its shutdown is complete.

    uvicorn then ends itself with the signal that it got, for example SIGTERM. Python
    calls no exit handler for a signal.
    """

    async def flush_and_send(message: Message) -> None:
        if message.get("type") in ("lifespan.shutdown.complete", "lifespan.shutdown.failed"):
            try:
                await _flush_before_exit()
            except Exception:
                pass
        await send(message)

    return flush_and_send


async def _flush_before_exit() -> None:
    client = _client()
    if client is None:
        return
    try:
        loop = asyncio.get_running_loop()
    except RuntimeError:  # The server runs trio. It has no open request at this time.
        client.flush_before_exit()
        return
    done = asyncio.Event()

    def flush() -> None:
        client.flush_before_exit()
        try:
            loop.call_soon_threadsafe(done.set)
        except RuntimeError:  # The loop closed before the end of the flush.
            pass

    # Not the executor of the loop: the app can use all its threads.
    threading.Thread(target=flush, name="mothtrap-flush", daemon=True).start()
    await done.wait()


def _factory(
    scope: Scope, recorder: _BodyRecorder | None
) -> Callable[[], _request.RequestInfo | None]:
    def build() -> _request.RequestInfo | None:
        client = _client()
        if client is None:
            return None
        headers = _request.asgi_headers(scope.get("headers") or [])
        query = scope.get("query_string") or b""
        address = scope.get("client")
        return _request.build(
            client.options,
            method=str(scope.get("method") or "GET"),
            url=_request.asgi_url(scope, headers),
            query_string=query.decode("latin-1") if isinstance(query, bytes) else str(query),
            headers=headers,
            remote_addr=str(address[0]) if address else None,
            read=recorder.read if recorder is not None else None,
        )

    return build


def _transaction(scope: Scope) -> str | None:
    """The route template that Starlette puts into the ASGI scope, with its prefixes."""
    route = scope.get("route")
    # New versions of FastAPI keep the path of a route with the prefix of its router here.
    context = (scope.get("fastapi") or {}).get("effective_route_context")
    if route is not None and getattr(context, "original_route", None) is route:
        route = context
    path = getattr(route, "path", None) or getattr(route, "path_format", None)
    if not isinstance(path, str) or not path:
        return None
    path = _mount_path(scope, path) + path
    method = scope.get("method")
    return f"{method} {path}" if isinstance(method, str) else path


def _mount_path(scope: Scope, route_path: str) -> str:
    """The path of the mounts around the route, with the names of their parameters."""
    base = scope.get("app_root_path")  # Only a mount sets it.
    root = scope.get("root_path")
    if not isinstance(base, str) or not isinstance(root, str) or not root.startswith(base):
        return ""
    parts = root[len(base) :].split("/")
    for name, value in reversed((scope.get("path_params") or {}).items()):
        if "{" + name not in route_path and str(value) in parts:
            # The last part with this value: a parameter comes after its fixed name.
            parts[len(parts) - 1 - parts[::-1].index(str(value))] = "{" + name + "}"
    return "/".join(parts)

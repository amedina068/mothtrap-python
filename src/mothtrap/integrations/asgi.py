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
from collections.abc import Awaitable, Callable, Iterator, MutableMapping
from types import TracebackType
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
        answered: list[tuple[BaseException, TracebackType | None]] = []
        with isolation_scope() as current:
            request = current.start_request()
            shared = current.share_user()
            current.set_request_factory(_factory(scope, recorder))
            # The router finds the route later, so a handled capture asks for it then.
            current.set_transaction_factory(lambda: _transaction(scope))

            async def watch(message: Message) -> None:
                # An exception handler of Starlette sends its answer in its except block.
                # Starlette can raise the exception again after the answer. Thus only the
                # end of the app tells if the exception is handled.
                if message.get("type") == "http.response.start" and message.get("status") == 500:
                    _, error, trace = sys.exc_info()
                    if error is not None and error is not before:
                        answered.append((error, trace))
                await send(message)

            try:
                await self.app(scope, receive, watch)
            except BaseException as error:
                if answered and answered[0][0] is not error:
                    _capture_answered(*answered[0], scope, current)
                _capture(error, scope, current, handled=False)
                raise
            else:
                if answered:
                    _capture_answered(*answered[0], scope, current)
            finally:
                answered.clear()  # The traceback has the frame that has this list.
                shared.close()
                request.is_over = True


def _capture_answered(
    error: BaseException, trace: TracebackType | None, scope: Scope, current: Any
) -> None:
    """Captures an exception that a handler answered with the status 500."""
    try:
        client = _client()
        # The app logged the cause, for example, and raised an HTTPException from it.
        if client is None or client.was_cause_captured(error):
            return
        # Starlette removes the traceback after the answer. This is not an assignment,
        # because a frozen dataclass refuses it.
        left = error.__traceback__
        BaseException.with_traceback(error, trace)
        try:
            _capture(error, scope, current, handled=True)
        finally:
            BaseException.with_traceback(error, left)
    except Exception:
        pass  # The app already answered. The class of its exception can fail here.


def _capture(error: BaseException, scope: Scope, current: Any, handled: bool) -> None:
    try:
        client = _client()
        if client is None or _is_normal_end(error):
            return
        given = current.transaction
        try:
            transaction = _transaction(scope)
            if transaction:
                current.set_transaction(transaction)
        except Exception:
            pass
        try:
            client.capture_exception(error, mechanism={"type": "asgi", "handled": handled})
        finally:
            # A task that still runs after the request can read this scope.
            current.set_transaction(given)
    except Exception:
        pass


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
    path = _mount_path(scope) + path
    method = scope.get("method")
    return f"{method} {path}" if isinstance(method, str) else path


def _mount_path(scope: Scope) -> str:
    """The templates of the mounts around the route, for example ``/shops/{shop}``.

    They come from the routes of the outer app, never from the URL, because the URL can
    have a secret. If the mounts are not certain, the result is empty. This occurs when an
    app is mounted two times, or when a mounted app does not show its routes.
    """
    routing: Any = sys.modules.get("starlette.routing")
    if routing is None:
        return ""
    try:
        routes = getattr(scope.get("router"), "routes", None)
        found = set(_prefixes(routes, scope["route"], "", routing.Mount))
    except Exception:  # The attribute ``routes`` of a mounted app can be a method.
        return ""
    path = found.pop() if len(found) == 1 else None
    return path or ""


def _prefixes(
    routes: Any,
    route: Any,
    prefix: str | None,
    mount: type[Any],
    in_router: bool = False,
    depth: int = 0,
) -> Iterator[str | None]:
    """The prefix of each place that has the route. None is a prefix that is not known."""
    for item in (routes or ()) if depth < 10 else ():
        if item is route:
            yield prefix
        elif isinstance(item, mount):
            # The path of a mount does not have the prefix of the FastAPI router around it.
            inner = None if prefix is None or in_router else prefix + item.path
            yield from _prefixes(item.routes, route, inner, mount, False, depth + 1)
        else:
            router = getattr(item, "original_router", None)
            children = getattr(item if router is None else router, "routes", None)
            in_child = in_router or router is not None
            yield from _prefixes(children, route, prefix, mount, in_child, depth + 1)

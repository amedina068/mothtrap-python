"""ASGI middleware for Starlette, FastAPI and other ASGI apps.

Each HTTP or WebSocket connection gets its own scope. The middleware
captures the exceptions that the app raises, then raises them again.

    from mothtrap.integrations.asgi import MothtrapASGIMiddleware

    app.add_middleware(MothtrapASGIMiddleware)   # Starlette and FastAPI
    app = MothtrapASGIMiddleware(app)            # any other ASGI app

With Starlette and FastAPI, the event gets the route template as the
transaction, for example ``GET /items/{item_id}``.
"""

from __future__ import annotations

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
        with isolation_scope() as current:
            current.set_request_factory(_factory(scope, recorder))
            try:
                await self.app(scope, receive, send)
            except BaseException as error:
                if not isinstance(error, (KeyboardInterrupt, SystemExit)):
                    transaction = _transaction(scope)
                    if transaction:
                        current.set_transaction(transaction)
                    active = _client()
                    if active is not None:
                        active.capture_exception(
                            error, mechanism={"type": "asgi", "handled": False}
                        )
                raise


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
    """The route template that Starlette puts into the ASGI scope."""
    route = scope.get("route")
    path = getattr(route, "path", None) or getattr(route, "path_format", None)
    if not isinstance(path, str) or not path:
        return None
    method = scope.get("method")
    return f"{method} {path}" if isinstance(method, str) else path

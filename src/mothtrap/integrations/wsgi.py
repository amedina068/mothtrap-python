"""WSGI middleware.

Each request gets its own scope, so the user and the breadcrumbs of one
request do not go into the events of another request. The middleware
captures the exceptions that the app raises, then raises them again.

    from mothtrap.integrations.wsgi import MothtrapWSGIMiddleware

    application = MothtrapWSGIMiddleware(application)
"""

from __future__ import annotations

import io
from collections.abc import Callable, Iterable, Iterator
from typing import Any

from mothtrap import _request
from mothtrap.scope import RequestMark, Scope, isolation_scope, use_scope

Environ = dict[str, Any]
StartResponse = Callable[..., Any]
WSGIApp = Callable[[Environ, StartResponse], Iterable[bytes]]


def _client() -> Any:
    from mothtrap.api import get_client

    return get_client()


def request_factory(environ: Environ) -> Callable[[], _request.RequestInfo | None]:
    """Reads the request data of a WSGI environ at capture time."""
    body: dict[str, bytes | None] = {}
    client = _client()
    if client is not None and client.options.request_body != "never":
        body["data"] = _buffer_body(environ, client.options.request_body)

    def build() -> _request.RequestInfo | None:
        current = _client()
        if current is None:
            return None
        remote = environ.get("REMOTE_ADDR")
        return _request.build(
            current.options,
            method=str(environ.get("REQUEST_METHOD") or "GET"),
            url=_request.wsgi_url(environ),
            query_string=str(environ.get("QUERY_STRING") or ""),
            headers=_request.wsgi_headers(environ),
            remote_addr=remote if isinstance(remote, str) else None,
            read=(lambda limit: body.get("data")) if "data" in body else None,
        )

    return build


def _buffer_body(environ: Environ, policy: str) -> bytes | None:
    """Reads a small JSON or form body, and gives the app a copy of it.

    The SDK reads the body only when the policy is not "never", and only
    when ``Content-Length`` is set and is in the limit of the policy.
    """
    limit = _request.SMALL_BODY if policy == "small" else _request.LARGE_BODY
    content_type = str(environ.get("CONTENT_TYPE") or "").lower()
    if "json" not in content_type and "application/x-www-form-urlencoded" not in content_type:
        return None
    length_text = str(environ.get("CONTENT_LENGTH") or "").strip()
    if not length_text.isdigit() or int(length_text) > limit:
        return None
    stream = environ.get("wsgi.input")
    if stream is None:
        return None
    try:
        data = bytes(stream.read(int(length_text)))
    except Exception:
        return None
    environ["wsgi.input"] = io.BytesIO(data)
    return data


class MothtrapWSGIMiddleware:
    """Captures the exceptions of a WSGI app, with one scope for each request."""

    def __init__(self, app: WSGIApp) -> None:
        self.app = app
        client = _client()
        if client is not None:
            client.add_integration("wsgi")

    def __call__(self, environ: Environ, start_response: StartResponse) -> Iterable[bytes]:
        with isolation_scope() as scope:
            request = scope.start_request()
            try:
                scope.set_request_factory(request_factory(environ))
            except Exception:
                pass
            try:
                result = self.app(environ, start_response)
            except BaseException as error:
                _capture(error)
                request.is_over = True
                raise
        # These results run no code of the app. The server needs the original object to
        # send a file with sendfile, or to set Content-Length.
        file_wrapper = environ.get("wsgi.file_wrapper")
        if type(result) in (list, tuple) or (
            isinstance(file_wrapper, type) and isinstance(result, file_wrapper)
        ):
            request.is_over = True
            return result
        return _ResponseIterator(result, scope, request)


class _ResponseIterator:
    """Captures an exception that the response iterator raises, in the request scope."""

    def __init__(self, result: Iterable[bytes], scope: Scope, request: RequestMark) -> None:
        self._result = result
        self._request = request
        self._scope = scope

    def __iter__(self) -> Iterator[bytes]:
        iterator = iter(self._result)
        while True:
            with use_scope(self._scope):
                try:
                    chunk = next(iterator)
                except StopIteration:
                    return
                except BaseException as error:
                    _capture(error)
                    raise
            yield chunk

    def close(self) -> None:
        close = getattr(self._result, "close", None)
        try:
            if callable(close):
                with use_scope(self._scope):
                    try:
                        close()
                    except BaseException as error:
                        _capture(error)
                        raise
        finally:
            self._request.is_over = True


def _capture(error: BaseException) -> None:
    if isinstance(error, (KeyboardInterrupt, SystemExit, GeneratorExit)):
        return
    client = _client()
    if client is not None:
        client.capture_exception(error, mechanism={"type": "wsgi", "handled": False})

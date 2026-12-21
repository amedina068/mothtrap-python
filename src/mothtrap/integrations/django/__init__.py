"""The Django integration: a middleware and an app config.

Add the app and the middleware in ``settings.py``:

    INSTALLED_APPS = ["mothtrap.integrations.django", ...]
    MIDDLEWARE = ["mothtrap.integrations.django.MothtrapMiddleware", ...]
    MOTHTRAP = {"environment": "production"}

The app config calls ``mothtrap.init(**settings.MOTHTRAP)`` and listens to
the signal ``got_request_exception``. The middleware gives each request its
own scope, the route as the transaction, and the request data. The user id
comes from ``request.user`` at capture time.
"""

from __future__ import annotations

import sys
from collections.abc import Callable
from typing import Any

from mothtrap import _request
from mothtrap.scope import isolation_scope, writable_scope

DJANGO_MECHANISM = {"type": "django", "handled": False}


def _client() -> Any:
    from mothtrap.api import get_client

    return get_client()


class MothtrapMiddleware:
    """Gives each request its own scope and captures the exceptions of the views."""

    sync_capable = True
    async_capable = False

    def __init__(self, get_response: Callable[[Any], Any]) -> None:
        self.get_response = get_response
        client = _client()
        if client is not None:
            client.add_integration("django")

    def __call__(self, request: Any) -> Any:
        with isolation_scope() as scope:
            scope.set_request_factory(request_factory(request))
            return self.get_response(request)

    def process_view(self, request: Any, view_func: Any, view_args: Any, view_kwargs: Any) -> None:
        try:
            transaction = _transaction(request)
            if transaction:
                writable_scope().set_transaction(transaction)
        except Exception:
            pass

    def process_exception(self, request: Any, exception: BaseException) -> None:
        client = _client()
        if client is not None:
            client.capture_exception(exception, mechanism=DJANGO_MECHANISM)


def on_request_exception(sender: Any = None, request: Any = None, **kwargs: Any) -> None:
    """The receiver of ``got_request_exception``. It captures the current exception."""
    client = _client()
    error = sys.exc_info()[1]
    if client is not None and error is not None:
        client.capture_exception(error, mechanism=DJANGO_MECHANISM)


def request_factory(request: Any) -> Callable[[], _request.RequestInfo | None]:
    """Reads the request data of a Django request at capture time."""

    def build() -> _request.RequestInfo | None:
        client = _client()
        if client is None:
            return None
        meta = getattr(request, "META", {}) or {}
        remote = meta.get("REMOTE_ADDR")
        info = _request.build(
            client.options,
            method=str(getattr(request, "method", None) or "GET"),
            url=_url(request, meta),
            query_string=str(meta.get("QUERY_STRING") or ""),
            headers=_request.wsgi_headers(meta),
            remote_addr=remote if isinstance(remote, str) else None,
            read=lambda limit: _body(request, limit),
        )
        info.user = _user(request)
        return info

    return build


def _url(request: Any, meta: dict[str, Any]) -> str:
    path = str(getattr(request, "path", "/") or "/")
    try:
        return str(request.build_absolute_uri(path))
    except Exception:
        # get_host() refuses a host that is not in ALLOWED_HOSTS.
        scheme = "https" if meta.get("wsgi.url_scheme") == "https" else "http"
        host = str(meta.get("SERVER_NAME") or "localhost")
        return f"{scheme}://{host}{path}"


def _body(request: Any, limit: int) -> bytes | None:
    try:
        return bytes(request.body[:limit])
    except Exception:
        # The app read the stream already, or the body is too large for Django.
        return None


def _user(request: Any) -> dict[str, Any] | None:
    user = getattr(request, "user", None)
    try:
        if user is None or not getattr(user, "is_authenticated", False):
            return None
        out: dict[str, Any] = {"id": str(user.pk)}
        email = getattr(user, "email", None)
        if isinstance(email, str) and email:
            out["email"] = email
        get_username = getattr(user, "get_username", None)
        if callable(get_username):
            out["username"] = str(get_username())
        return out
    except Exception:
        return None


def _transaction(request: Any) -> str | None:
    match = getattr(request, "resolver_match", None)
    if match is None:
        return None
    route = getattr(match, "route", None)
    if isinstance(route, str) and route:
        path = route if route.startswith("/") else "/" + route
    else:
        name = getattr(match, "view_name", None)
        if not isinstance(name, str) or not name:
            return None
        path = name
    return f"{request.method} {path}"

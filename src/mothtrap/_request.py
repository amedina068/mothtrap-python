"""Builds the request object of an event (PROTOCOL.md, section 10, "request").

It obeys the header allow list and the body policy. The SDK never sends
cookies, ``Authorization``, ``Proxy-Authorization`` or ``Set-Cookie``,
unless the app adds the name to ``request_headers``.
"""

from __future__ import annotations

import json
import re
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass
from typing import Any
from urllib.parse import parse_qs

from mothtrap import _logger
from mothtrap.options import Options
from mothtrap.serializer import MAX_KEYS, cut, serialize

SMALL_BODY = 10 * 1024
LARGE_BODY = 64 * 1024
_TRACEPARENT = re.compile(r"^[0-9a-f]{2}-([0-9a-f]{32})-([0-9a-f]{16})-[0-9a-f]{2}$")


@dataclass
class RequestInfo:
    """The request object, the client address, the traceparent header and the user.

    ``user`` is the user that the SDK finds itself, for example the user of a Django
    session. The client keeps only its id and the fields that the options allow. The user
    that the app gives is in ``Scope.user``, and it wins.
    """

    request: dict[str, Any]
    ip: str | None = None
    traceparent: str | None = None
    user: dict[str, Any] | None = None


def header_case(name: str) -> str:
    return "-".join(part.capitalize() for part in name.lower().split("-"))


def filter_headers(headers: Mapping[str, str], options: Options) -> dict[str, str]:
    """Keeps the headers of the allow list, in their usual case."""
    allowed = options.allowed_headers()
    # X-Forwarded-For holds the IP address of the client. It needs
    # send_user_ip, or the name in request_headers.
    forwarded = options.send_user_ip or "x-forwarded-for" in {
        name.lower() for name in options.request_headers
    }
    out: dict[str, str] = {}
    for name, value in headers.items():
        lower = name.lower()
        if lower == "x-forwarded-for" and not forwarded:
            continue
        if lower in allowed:
            out[header_case(lower)] = cut(str(value), 1024)
    return out


def query_data(query_string: str) -> dict[str, str | list[str]]:
    """Reads a query string. A key with more than one value keeps a list."""
    out: dict[str, str | list[str]] = {}
    try:
        parsed = parse_qs(query_string, keep_blank_values=True, max_num_fields=1000)
    except ValueError:
        return out
    for name, values in parsed.items():
        if len(out) >= MAX_KEYS:
            break
        key = cut(name, 200)
        if len(values) == 1:
            out[key] = cut(values[0], 1024)
        else:
            out[key] = [cut(value, 1024) for value in values[:MAX_KEYS]]
    return out


def read_body(
    options: Options,
    content_type: str,
    length: int | None,
    read: Callable[[int], bytes | None] | None,
) -> tuple[Any, str | None]:
    """Applies the body policy. Returns the body and the reason of a missing body.

    ``read(limit)`` returns at most ``limit`` bytes of the body, or None when
    the SDK cannot read the body.
    """
    policy = options.request_body
    if policy == "never":
        return None, "policy"
    limit = SMALL_BODY if policy == "small" else LARGE_BODY
    content_type = content_type.lower()
    is_json = "json" in content_type
    is_form = "application/x-www-form-urlencoded" in content_type
    if "multipart/form-data" in content_type or (not is_json and not is_form and (length or 0) > 0):
        return None, "binary"
    if length is not None and length > limit:
        return None, "too_large"
    if not is_json and not is_form:
        return None, None
    if read is None:
        return None, "not_read"
    try:
        raw = read(limit + 1)
    except _logger.time_limits:
        raise
    except Exception:
        return None, "not_read"
    if raw is None:
        return None, "not_read"
    if len(raw) > limit:
        return None, "too_large"
    text = raw.decode("utf-8", "replace")
    if is_form:
        return query_data(text), None
    try:
        decoded = json.loads(text) if text.strip() else None
    except (ValueError, RecursionError):
        return cut(text, 1024), None
    if isinstance(decoded, (dict, list)):
        return serialize(decoded), None
    return (cut(text, 1024), None) if text else (None, None)


def trace_from(traceparent: str | None) -> dict[str, str] | None:
    """Reads the W3C traceparent header into the trace object of the event."""
    if not traceparent:
        return None
    match = _TRACEPARENT.match(traceparent.strip().lower())
    if match is None:
        return None
    return {"trace_id": match.group(1), "parent_span_id": match.group(2)}


def build(
    options: Options,
    *,
    method: str,
    url: str,
    query_string: str,
    headers: Mapping[str, str],
    remote_addr: str | None,
    read: Callable[[int], bytes | None] | None = None,
) -> RequestInfo:
    """Builds the request object with the allow list and the body policy."""
    lower = {name.lower(): value for name, value in headers.items()}
    request: dict[str, Any] = {
        "method": re.sub(r"[^A-Z]", "", (method or "GET").upper())[:16] or "GET",
        "url": cut(url.split("#", 1)[0].split("?", 1)[0], 2048),
    }
    query = query_data(query_string) if query_string else {}
    if query:
        request["query"] = query
    allowed = filter_headers(lower, options)
    if allowed:
        request["headers"] = allowed
    length_text = lower.get("content-length", "").strip()
    length = int(length_text) if length_text.isdigit() else None
    body, omitted = read_body(options, lower.get("content-type", ""), length, read)
    if body is not None:
        request["body"] = body
    if omitted is not None:
        request["body_omitted"] = omitted
    return RequestInfo(request, remote_addr, lower.get("traceparent"))


def wsgi_headers(environ: Mapping[str, Any]) -> dict[str, str]:
    headers: dict[str, str] = {}
    for key, value in environ.items():
        if not isinstance(value, str):
            continue
        if key.startswith("HTTP_"):
            headers[key[5:].replace("_", "-").lower()] = value
        elif key in ("CONTENT_TYPE", "CONTENT_LENGTH") and value:
            headers[key.replace("_", "-").lower()] = value
    return headers


def wsgi_url(environ: Mapping[str, Any]) -> str:
    scheme = str(environ.get("wsgi.url_scheme") or "http")
    host = environ.get("HTTP_HOST")
    if not host:
        host = str(environ.get("SERVER_NAME") or "localhost")
        port = str(environ.get("SERVER_PORT") or "")
        if port and (scheme, port) not in (("http", "80"), ("https", "443")):
            host = f"{host}:{port}"
    path = str(environ.get("SCRIPT_NAME") or "") + str(environ.get("PATH_INFO") or "/")
    return f"{scheme}://{host}{_latin1_to_text(path)}"


def _latin1_to_text(value: str) -> str:
    """PEP 3333 puts the bytes of the path into a latin-1 string."""
    try:
        return value.encode("latin-1").decode("utf-8", "replace")
    except UnicodeEncodeError:
        return value


def asgi_headers(raw: Iterable[tuple[bytes, bytes]]) -> dict[str, str]:
    headers: dict[str, str] = {}
    for name, value in raw:
        key = name.decode("latin-1").lower()
        text = value.decode("latin-1")
        headers[key] = f"{headers[key]}, {text}" if key in headers else text
    return headers


def asgi_url(scope: Mapping[str, Any], headers: Mapping[str, str]) -> str:
    scheme = str(scope.get("scheme") or "http")
    host = headers.get("host")
    if not host:
        server = scope.get("server")
        if server and len(server) == 2 and server[0]:
            host = str(server[0])
            port = server[1]
            if port and (scheme, port) not in (("http", 80), ("https", 443)):
                host = f"{host}:{port}"
        else:
            host = "localhost"
    root = str(scope.get("root_path") or "")
    path = str(scope.get("path") or "/")
    # Starlette puts the root path into the path. Other servers do not.
    if root and not path.startswith(root):
        path = root + path
    return f"{scheme}://{host}{path}"

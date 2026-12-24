"""The HTTP client of the SDK. It uses the standard library only.

The timeout of ``http.client`` applies to each read, so a server that sends
one byte at a time holds the caller with no limit. This client gives one time
limit to the full request: the connect, the TLS handshake, the send, and each
read of the headers and of the body. The DNS lookup has no time limit in the
standard library. It runs in the background thread, so the app does not wait.
"""

from __future__ import annotations

import functools
import http.client
import io
import json
import socket
import time
import urllib.error
import urllib.request
from dataclasses import dataclass
from typing import Any, Protocol

MAX_RESPONSE_BYTES = 64 * 1024


class NetworkError(Exception):
    """The request did not get an answer."""

    def __init__(self, message: str, timed_out: bool = False) -> None:
        super().__init__(message)
        self.timed_out = timed_out


@dataclass
class HttpResponse:
    status: int
    headers: dict[str, str]
    body: bytes

    def header(self, name: str) -> str | None:
        return self.headers.get(name.lower())

    def json(self) -> dict[str, Any] | None:
        try:
            value = json.loads(self.body.decode("utf-8"))
        except (ValueError, RecursionError):
            return None
        return value if isinstance(value, dict) else None


class HttpClient(Protocol):
    def post(
        self, url: str, headers: dict[str, str], body: bytes, timeout: float
    ) -> HttpResponse: ...


def _body(response: Any) -> bytes:
    """Reads the body. A body over the limit is not from Mothtrap, so it becomes empty."""
    data: bytes = response.read(MAX_RESPONSE_BYTES + 1)
    return data if len(data) <= MAX_RESPONSE_BYTES else b""


def _remaining(deadline: float) -> float:
    left = deadline - time.monotonic()
    if left <= 0:
        raise TimeoutError("The request took too long.")
    return left


class _DeadlineReader(io.RawIOBase):
    """Reads from a socket. Each read gets only the time that is left."""

    def __init__(self, sock: socket.socket, deadline: float) -> None:
        self._sock = sock
        self._raw = sock.makefile("rb", buffering=0)
        self._deadline = deadline

    def readable(self) -> bool:
        return True

    def readinto(self, buffer: Any) -> int | None:
        self._sock.settimeout(_remaining(self._deadline))
        return self._raw.readinto(buffer)

    def close(self) -> None:
        if not self.closed:
            self._raw.close()
        super().close()


class _DeadlineResponse(http.client.HTTPResponse):
    def __init__(self, sock: socket.socket, *args: Any, deadline: float, **kwargs: Any) -> None:
        super().__init__(sock, *args, **kwargs)
        plain = self.fp
        self.fp = io.BufferedReader(_DeadlineReader(sock, deadline))
        plain.close()


def _connect(
    deadline: float, address: tuple[str, int], timeout: Any = None, source: Any = None
) -> socket.socket:
    """Connects to the first address that answers. The addresses share the time."""
    found = socket.getaddrinfo(address[0], address[1], 0, socket.SOCK_STREAM)
    problem: OSError = OSError("The name has no address.")
    for index, (family, kind, protocol, _, target) in enumerate(found):
        sock = None
        try:
            left = _remaining(deadline)
            sock = socket.socket(family, kind, protocol)
            sock.settimeout(left / (len(found) - index))
            if source:
                sock.bind(source)
            sock.connect(target)
            sock.settimeout(_remaining(deadline))
            return sock
        except OSError as error:
            problem = error
            if sock is not None:
                sock.close()
    raise problem


class _HTTPConnection(http.client.HTTPConnection):
    """A connection with one time limit from its start to its last read."""

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        self._deadline = time.monotonic() + float(self.timeout or 0.0)
        connection: Any = self
        connection._create_connection = functools.partial(_connect, self._deadline)
        connection.response_class = functools.partial(_DeadlineResponse, deadline=self._deadline)

    def send(self, data: Any) -> None:
        if self.sock is None:
            self.connect()
        self.sock.settimeout(_remaining(self._deadline))
        super().send(data)


class _HTTPSConnection(_HTTPConnection, http.client.HTTPSConnection):
    """The same time limit for HTTPS. The connect includes the TLS handshake."""


class _HTTPHandler(urllib.request.HTTPHandler):
    def http_open(self, req: urllib.request.Request) -> http.client.HTTPResponse:
        return self.do_open(_HTTPConnection, req)


class _HTTPSHandler(urllib.request.HTTPSHandler):
    def https_open(self, req: urllib.request.Request) -> http.client.HTTPResponse:
        return self.do_open(_HTTPSConnection, req, context=getattr(self, "_context", None))


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    """Never follows a redirect, so the key never goes to another host."""

    def redirect_request(self, *args: Any, **kwargs: Any) -> None:
        return None


class UrllibClient:
    """The HTTP client of the standard library, with one time limit for each request."""

    def __init__(self) -> None:
        self._opener: urllib.request.OpenerDirector | None = None
        self._socket_type: type | None = None

    def _open(self, request: urllib.request.Request, timeout: float) -> Any:
        # The opener holds a TLS context. If gevent replaces the sockets later, a context
        # from before does not work with the new ones.
        if self._opener is None or self._socket_type is not socket.socket:
            self._socket_type = socket.socket
            self._opener = urllib.request.build_opener(
                _NoRedirect(), _HTTPHandler(), _HTTPSHandler()
            )
        return self._opener.open(request, timeout=timeout)

    def post(self, url: str, headers: dict[str, str], body: bytes, timeout: float) -> HttpResponse:
        request = urllib.request.Request(url, data=body, headers=headers, method="POST")  # noqa: S310
        try:
            with self._open(request, timeout) as response:
                return HttpResponse(
                    response.status,
                    {name.lower(): value for name, value in response.headers.items()},
                    _body(response),
                )
        except urllib.error.HTTPError as error:
            with error:
                try:
                    data = _body(error)
                except Exception:
                    data = b""
            headers = {name.lower(): value for name, value in (error.headers or {}).items()}
            return HttpResponse(error.code, headers, data)
        except (OSError, http.client.HTTPException, ValueError) as error:
            cause = getattr(error, "reason", None)
            timed_out = isinstance(error, TimeoutError) or isinstance(cause, TimeoutError)
            raise NetworkError(str(cause or error) or type(error).__name__, timed_out) from error

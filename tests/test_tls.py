"""Tests of the HTTPS path against a real TLS server on 127.0.0.1.

``tls/localhost.pem`` has a self-signed certificate for ``localhost`` and its
private key. It is for these tests only.
"""

from __future__ import annotations

import contextlib
import socket
import ssl
import time
from collections.abc import Callable, Iterator
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from mothtrap._http import NetworkError, UrllibClient

from .test_outage import Clock, drip, tcp_server
from .test_transport import accepted

CERTIFICATE = Path(__file__).parent / "tls" / "localhost.pem"
ANSWER = (
    b"HTTP/1.1 202 Accepted\r\nContent-Type: application/json\r\n"
    b"Content-Length: %d\r\nConnection: close\r\n\r\n%s"
)


@pytest.fixture(autouse=True)
def trust_the_test_certificate(monkeypatch: pytest.MonkeyPatch) -> None:
    # UrllibClient() reads the variable, so it comes before each client.
    monkeypatch.setenv("SSL_CERT_FILE", str(CERTIFICATE))


@contextlib.contextmanager
def tls_server(answer: Callable[[Any], None]) -> Iterator[str]:
    """Runs ``answer`` for each connection, after the TLS handshake."""
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    context.load_cert_chain(CERTIFICATE)

    def handle(connection: socket.socket) -> None:
        with context.wrap_socket(connection, server_side=True) as secure:
            answer(secure)

    with tcp_server(handle) as url:
        yield url.replace("http://127.0.0.1", "https://localhost")


def read_request(connection: Any) -> bytes:
    data = b""
    while b"\r\n\r\n" not in data:
        data += connection.recv(65536)
    head, _, body = data.partition(b"\r\n\r\n")
    length = int(head.lower().split(b"content-length: ")[1].split(b"\r\n")[0])
    while len(body) < length:
        body += connection.recv(65536)
    return body


def test_a_complete_answer_over_tls() -> None:
    body = accepted().body
    seen: list[bytes] = []

    def answer(connection: Any) -> None:
        seen.append(read_request(connection))
        connection.sendall(ANSWER % (len(body), body))

    # The body is larger than one TLS record.
    sent = bytes(range(256)) * 400
    with tls_server(answer) as url:
        response = UrllibClient().post(url, {}, sent, 10.0)
    assert (response.status, response.body) == (202, body)
    assert seen == [sent]


def test_an_unknown_certificate_is_refused(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("SSL_CERT_FILE")
    with (
        tls_server(lambda connection: None) as url,
        pytest.raises(NetworkError, match="certificate"),
    ):
        UrllibClient().post(url, {}, b"{}", 10.0)


def fails_in_time(url: str, body: bytes = b"{}") -> None:
    """The limit is 0.5 seconds. Without the total limit, the request takes 10 or more."""
    started = time.monotonic()
    with pytest.raises(NetworkError) as caught:
        UrllibClient().post(url, {}, body, 0.5)
    assert caught.value.timed_out
    assert time.monotonic() - started < 5


def test_an_answer_one_byte_at_a_time_ends_in_time() -> None:
    with tls_server(drip(b"HTTP/1.1 202 Accepted\r\nX-Slow: ")) as url:
        fails_in_time(url)


def test_a_handshake_that_does_not_end() -> None:
    # The record header tells of 16,000 bytes, so the client reads until the limit.
    with tcp_server(drip(b"\x16\x03\x03\x3e\x80")) as url:
        fails_in_time(url.replace("http://127.0.0.1", "https://localhost"))


def test_a_server_that_never_reads() -> None:
    with tls_server(lambda connection: time.sleep(10)) as url:
        fails_in_time(url, b"x" * 20_000_000)


def test_a_server_that_reads_slowly() -> None:
    def answer(connection: Any) -> None:
        for _ in range(60):
            connection.recv(16384)
            time.sleep(0.2)

    with tls_server(answer) as url:
        fails_in_time(url, b"x" * 20_000_000)


@pytest.mark.parametrize("scheme", ["http", "https"])
def test_all_the_addresses_share_the_time(monkeypatch: pytest.MonkeyPatch, scheme: str) -> None:
    """A fake clock: each connect uses all the time that its socket has."""
    clock = Clock()
    connects: list[Any] = []

    class DeadSocket:
        def __init__(self, *args: Any) -> None:
            self.timeout = 0.0

        def settimeout(self, value: float) -> None:
            self.timeout = value

        def connect(self, address: Any) -> None:
            connects.append(address)
            clock.now += self.timeout
            raise TimeoutError("timed out")

        def close(self) -> None:
            pass

    def addresses(*args: Any, **kwargs: Any) -> list[Any]:
        kind = (socket.AF_INET, socket.SOCK_STREAM, 6, "")
        return [(*kind, (f"127.0.0.{number}", 443)) for number in (1, 2, 3)]

    client = UrllibClient()
    monkeypatch.setattr("mothtrap._http.time", SimpleNamespace(monotonic=clock.monotonic))
    monkeypatch.setattr(socket, "socket", DeadSocket)
    monkeypatch.setattr(socket, "getaddrinfo", addresses)
    with pytest.raises(NetworkError):
        client.post(f"{scheme}://errors.example.com/", {}, b"{}", 6.0)
    assert len(connects) == 3
    assert clock.now - 1000 == pytest.approx(6.0)


def test_the_connect_and_each_write_share_the_time(monkeypatch: pytest.MonkeyPatch) -> None:
    """The connect takes 1 second, the headers take 2, and the body gets the rest."""
    clock = Clock()

    class SlowSocket:
        def __init__(self, *args: Any) -> None:
            self.timeout = 0.0
            self.writes = 0

        def settimeout(self, value: float) -> None:
            self.timeout = value

        def setsockopt(self, *args: Any) -> None:
            pass

        def connect(self, address: Any) -> None:
            clock.now += 1

        def sendall(self, data: Any) -> None:
            self.writes += 1
            if self.writes == 1:
                clock.now += 2
            else:
                clock.now += self.timeout
                raise TimeoutError("timed out")

        def close(self) -> None:
            pass

    def addresses(*args: Any, **kwargs: Any) -> list[Any]:
        return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("127.0.0.1", 80))]

    client = UrllibClient()
    monkeypatch.setattr("mothtrap._http.time", SimpleNamespace(monotonic=clock.monotonic))
    monkeypatch.setattr(socket, "socket", SlowSocket)
    monkeypatch.setattr(socket, "getaddrinfo", addresses)
    with pytest.raises(NetworkError):
        client.post("http://errors.example.com/", {}, b"{}", 6.0)
    assert clock.now - 1000 == pytest.approx(6.0)

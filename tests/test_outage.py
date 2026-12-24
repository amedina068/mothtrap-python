"""Tests of the outage pause and of the time limits (PROTOCOL.md, section 7)."""

from __future__ import annotations

import contextlib
import json
import os
import socket
import subprocess
import sys
import threading
import time
from collections.abc import Callable, Iterator
from typing import Any

import pytest

import mothtrap
from mothtrap._http import HttpResponse, NetworkError, UrllibClient
from mothtrap._logger import SdkLogger
from mothtrap.options import build_options
from mothtrap.transport import BackgroundWorker, HttpTransport, SendState

from .conftest import SERVER_KEY
from .test_transport import SDK, FakeHttp, Recorder, accepted, error, item, transport

HTML = b"<html>maintenance</html>"


class Clock:
    """Replaces the module ``time`` of the transport."""

    def __init__(self) -> None:
        self.now = 1000.0

    def monotonic(self) -> float:
        return self.now

    def time(self) -> float:
        return self.now


@pytest.fixture
def clock(monkeypatch: pytest.MonkeyPatch) -> Clock:
    found = Clock()
    monkeypatch.setattr("mothtrap.transport.time", found)
    return found


def html(status: int, **headers: str) -> HttpResponse:
    return HttpResponse(status, {k.replace("_", "-"): v for k, v in headers.items()}, HTML)


@pytest.mark.parametrize(
    ("answer", "requests"),
    [
        (NetworkError("refused"), 4),
        (error(408), 4),
        (error(500, "internal"), 4),
        (error(502), 4),
        (error(503, "cannot_store"), 4),
        (error(504), 4),
        # These answers get no retry.
        (error(501), 1),
        (html(522), 1),
        (html(200), 1),
        (HttpResponse(200, {}, b'{"ok": true}'), 1),
        (HttpResponse(202, {}, b'{"accepted": 1}'), 1),
        (HttpResponse(204, {}, b""), 1),
        (html(301, location="https://other.example.com/"), 1),
        (html(302, location="https://other.example.com/"), 1),
        (html(401), 1),
        (html(403), 1),
        (html(404), 1),
        (html(405), 1),
        (HttpResponse(403, {}, b'{"error": "forbidden"}'), 1),
        (HttpResponse(403, {}, b'{"error": {"code": 403}}'), 1),
    ],
)
def test_an_outage_starts_a_pause(clock: Clock, answer: Any, requests: int) -> None:
    http = FakeHttp(*[answer] * requests)
    recorder = Recorder()
    sender = transport(http, recorder)
    sender.send([item(1)], SDK)
    assert len(http.requests) == requests
    assert sender.state.is_paused()
    # No turn-off: the server can come back.
    assert sender.state.disabled_reason() is None

    clock.now += 59
    for number in range(2, 5):
        assert sender.send([item(number)], SDK) == []
    assert len(http.requests) == requests
    # The event of the failed send, and the three events of the pause.
    assert sender.state.dropped == {"event": 4}
    # One line for the pause, not one for each dropped event.
    assert len(recorder.errors) == 1
    assert "The SDK drops all events for 60 seconds." in recorder.errors[0]

    clock.now += 2
    sender.send([item(5)], SDK)
    sender.send([item(6)], SDK)
    assert len(http.requests) == requests + 2
    assert not sender.state.needs_probe()


def test_the_probe_is_one_request(clock: Clock) -> None:
    http = FakeHttp(*[error(503) for _ in range(5)])
    recorder = Recorder()
    sender = transport(http, recorder)
    sender.send([item(1)], SDK)
    assert len(http.requests) == 4
    clock.now += 61
    sender.send([item(2)], SDK)
    assert len(http.requests) == 5
    assert sender.state.is_paused()
    # The second pause has its own line.
    assert len(recorder.errors) == 2
    # After a good probe, the retries are back.
    clock.now += 61
    http.answers = [accepted(), error(503), accepted()]
    sender.send([item(3)], SDK)
    sender.send([item(4)], SDK)
    assert len(http.requests) == 8


def test_a_refusal_with_a_code_turns_the_sdk_off(clock: Clock) -> None:
    http = FakeHttp(error(403, "key_disabled"))
    sender = transport(http, Recorder())
    sender.send([item(1)], SDK)
    assert sender.state.disabled_reason() == "key_disabled"
    assert not sender.state.is_paused()
    clock.now += 61
    sender.send([item(2)], SDK)
    assert len(http.requests) == 1


def test_the_longer_wait_wins(clock: Clock) -> None:
    http = FakeHttp(error(503, "busy", retry_after="120"))
    sender = transport(http, Recorder())
    sender.send([item(1)], SDK)
    # The server asks for a longer wait than the SDK accepts between two retries.
    assert len(http.requests) == 1
    clock.now += 119
    assert sender.state.is_paused()
    clock.now += 2
    assert not sender.state.is_paused()


@pytest.mark.parametrize(
    ("answer", "seconds"),
    [
        (html(503, retry_after="999999"), 3600),
        (html(404, retry_after="999999"), 3600),
        (error(503, "busy", retry_after="7200"), 7200),
        (html(522, retry_after="-1"), 60),
        (html(522, retry_after="5"), 60),
    ],
)
def test_a_proxy_can_ask_for_one_hour_at_most(
    clock: Clock, answer: HttpResponse, seconds: int
) -> None:
    sender = transport(FakeHttp(answer), Recorder())
    sender.send([item(1)], SDK)
    clock.now += seconds - 1
    assert sender.state.is_paused()
    clock.now += 2
    assert not sender.state.is_paused()


def test_a_second_start_never_makes_a_pause_shorter(clock: Clock) -> None:
    state = SendState()
    state.pause(120)
    state.pause(60)
    clock.now += 119
    assert state.is_paused()
    state.pause(60)
    clock.now += 59
    assert state.is_paused()


def test_a_rate_limit_entry_keeps_its_value(clock: Clock) -> None:
    state = SendState()
    assert state.apply_rate_limit_header("86400:feedback:server:unsupported, -5:event:project")
    clock.now += 86399
    assert state.is_blocked("feedback")
    assert not state.is_blocked("event")


@pytest.mark.parametrize(
    ("answer", "cause"),
    [
        (NetworkError("The read timed out", timed_out=True), "a timeout"),
        (NetworkError("refused"), "a network error (refused)"),
        (html(522), "the answer 522"),
        (
            html(302, location="https://user:secret@login.example.net/x?key=1"),
            "the answer 302, a redirect to login.example.net. The SDK does not follow a redirect",
        ),
    ],
)
def test_the_log_line_of_a_pause(clock: Clock, answer: Any, cause: str) -> None:
    recorder = Recorder()
    sender = HttpTransport(
        "https://user:secret@errors.example.com/base",
        SERVER_KEY,
        recorder.logger(),
        max_retries=0,
        http=FakeHttp(answer),
    )
    sender.send([item(1)], SDK)
    assert recorder.errors == [
        "[mothtrap] The send to errors.example.com failed. "
        f"The cause is {cause}. The SDK drops all events for 60 seconds."
    ]


def test_one_request_has_10_seconds_at_most() -> None:
    timeouts: list[float] = []

    class Http(FakeHttp):
        def post(self, url: str, headers: Any, body: bytes, timeout: float) -> HttpResponse:
            timeouts.append(timeout)
            return super().post(url, headers, body, timeout)

    transport(Http(), Recorder(), timeout=60.0).send([item(1)], SDK)
    transport(Http(), Recorder(), timeout=3.0).send([item(1)], SDK)
    assert timeouts == [10.0, 3.0]


def test_the_length_of_the_pause_is_an_option(clock: Clock) -> None:
    sender = transport(FakeHttp(html(522)), Recorder(), outage_pause=2.0)
    sender.send([item(1)], SDK)
    clock.now += 1.9
    assert sender.state.is_paused()
    clock.now += 0.2
    assert not sender.state.is_paused()
    assert build_options(outage_pause=2).outage_pause == 2.0


def test_the_worker_drops_the_items_that_waited(clock: Clock) -> None:
    entered, release = threading.Event(), threading.Event()

    class SlowOutage(FakeHttp):
        def post(self, *args: Any, **kwargs: Any) -> HttpResponse:
            entered.set()
            assert release.wait(10)
            return super().post(*args, **kwargs)

    http = SlowOutage(html(522))
    sender = transport(http, Recorder())
    worker = BackgroundWorker(sender, lambda: SDK, Recorder().logger(), state=sender.state)
    worker.submit(item(1), 10)
    first = threading.Thread(target=worker.flush, args=(10,))
    first.start()
    assert entered.wait(10)
    for number in (2, 3, 4):
        worker.submit(item(number), 10)
    release.set()
    first.join(10)
    assert worker.flush(10)
    assert sender.state.dropped == {"event": 4}
    clock.now += 61
    worker.submit(item(5), 10)
    assert worker.flush(10)
    assert len(http.requests) == 2
    assert [found["id"][-1] for found in http.batch(1)["items"]] == ["5"]
    worker.close(5)


def test_close_does_not_wait_during_a_pause() -> None:
    waits: list[float] = []

    class Worker(BackgroundWorker):
        def flush(self, timeout: float) -> bool:
            waits.append(timeout)
            return True

    sender = transport(FakeHttp(), Recorder())
    Worker(sender, lambda: SDK, Recorder().logger(), state=sender.state).close(2.0)
    sender.state.pause(60)
    Worker(sender, lambda: SDK, Recorder().logger(), state=sender.state).close(2.0)
    assert waits == [2.0, 0.0]


def test_a_dropped_event_costs_nothing(monkeypatch: pytest.MonkeyPatch) -> None:
    """During a pause and with a full queue, the SDK builds no event."""
    client = mothtrap.Client(
        build_options(url="http://127.0.0.1:9", key=SERVER_KEY, max_queue_size=1)
    )
    built: list[object] = []
    monkeypatch.setattr(client.events, "from_exception", lambda *args: built.append(args))
    monkeypatch.setattr(client.events, "from_message", lambda *args: built.append(args))
    assert client.state is not None
    assert client._worker is not None
    client.state.pause(60)
    assert client.capture_exception(ValueError("one")) is None
    assert client.capture_message("two") is None
    assert built == []
    assert client.state.dropped == {"event": 2}
    client.state.resume()
    client._worker._pending = 1
    assert client.capture_exception(ValueError("three")) is None
    assert built == []
    assert client.state.dropped == {"event": 3}
    client._worker._pending = 0
    client.close(0)


def test_the_queue_has_a_byte_limit() -> None:
    gate = threading.Event()

    class Slow:
        def send(self, items: Any, sdk: Any) -> list[Any]:
            gate.wait(10)
            return []

    sender = transport(FakeHttp(), Recorder())
    worker = BackgroundWorker(
        Slow(), lambda: SDK, Recorder().logger(), max_queue_bytes=1000, state=sender.state
    )
    # An empty queue takes an item of each size, so a large event is not lost.
    assert worker.submit(item(1), 5000)
    assert worker.is_full()
    assert not worker.submit(item(2), 1)
    assert sender.state.dropped == {"event": 1}
    gate.set()
    assert worker.flush(10)
    assert worker.submit(item(3), 600)
    assert not worker.submit(item(4), 600)
    assert worker.submit(item(5), 300)
    assert worker.close(10)


# A real socket. The fake server is on 127.0.0.1 only.


@contextlib.contextmanager
def tcp_server(answer: Callable[[socket.socket], None]) -> Iterator[str]:
    """Runs ``answer`` for each connection, in its own thread."""
    listener = socket.create_server(("127.0.0.1", 0))

    def handle(connection: socket.socket) -> None:
        with connection, contextlib.suppress(OSError):
            answer(connection)

    def accept() -> None:
        with contextlib.suppress(OSError):
            while True:
                connection, _ = listener.accept()
                threading.Thread(target=handle, args=(connection,), daemon=True).start()

    threading.Thread(target=accept, daemon=True).start()
    try:
        yield f"http://127.0.0.1:{listener.getsockname()[1]}/"
    finally:
        # A close does not wake a thread that is in accept().
        with contextlib.suppress(OSError):
            listener.shutdown(socket.SHUT_RDWR)
        listener.close()


def drip(prefix: bytes) -> Callable[[socket.socket], None]:
    """Sends one byte each 50 ms with no end, so no single read is slow."""

    def answer(connection: socket.socket) -> None:
        connection.recv(65536)
        connection.sendall(prefix)
        for _ in range(400):
            connection.sendall(b"a")
            time.sleep(0.05)

    return answer


@pytest.mark.parametrize(
    "prefix",
    [
        b"HTTP/1.1 ",
        b"HTTP/1.1 200 OK\r\nX-Slow: ",
        b"HTTP/1.1 200 OK\r\nContent-Length: 60000\r\n\r\n",
        b"HTTP/1.1 500 Error\r\nContent-Length: 60000\r\n\r\n",
    ],
)
def test_the_timeout_applies_to_the_full_request(prefix: bytes) -> None:
    # The server needs 20 seconds. A limit for each read never ends the request.
    with tcp_server(drip(prefix)) as url:
        started = time.monotonic()
        try:
            response = UrllibClient().post(url, {}, b"{}", 0.5)
        except NetworkError:
            pass
        else:
            assert response.status == 500
            assert response.body == b""
        assert time.monotonic() - started < 8


def test_an_answer_of_a_real_socket_is_complete() -> None:
    body = json.dumps({"accepted": 1, "items": [], "text": "x" * 20_000}).encode()

    def answer(connection: socket.socket) -> None:
        connection.recv(65536)
        connection.sendall(b"HTTP/1.1 202 Accepted\r\nX-Test: Yes\r\n")
        connection.sendall(b"Content-Length: %d\r\n\r\n" % len(body) + body)

    with tcp_server(answer) as url:
        response = UrllibClient().post(url, {"A": "b"}, b"{}", 10)
    assert (response.status, response.header("x-test"), response.body) == (202, "Yes", body)


@pytest.mark.parametrize("status", [b"202 Accepted", b"403 Forbidden"])
def test_an_answer_over_64_kib_is_not_from_mothtrap(status: bytes) -> None:
    # The JSON is correct, and also its first 64 KiB are correct JSON.
    body = b'{"items": [], "error": {"code": "key_disabled"}}' + b" " * 70_000

    def answer(connection: socket.socket) -> None:
        connection.recv(65536)
        connection.sendall(b"HTTP/1.1 " + status + b"\r\n")
        connection.sendall(b"Content-Length: %d\r\n\r\n" % len(body) + body)

    with tcp_server(answer) as url:
        sender = HttpTransport(url, SERVER_KEY, Recorder().logger())
        sender.send([item(1)], SDK)
    assert sender.state.is_paused()
    assert sender.state.disabled_reason() is None


def test_a_server_that_comes_back_gets_the_new_events() -> None:
    up = threading.Event()
    seen: list[bytes] = []

    def answer(connection: socket.socket) -> None:
        seen.append(connection.recv(65536))
        body = b'{"accepted": 1, "items": []}' if up.is_set() else HTML
        status = b"202 Accepted" if up.is_set() else b"522 Down"
        connection.sendall(
            b"HTTP/1.1 " + status + b"\r\nContent-Length: %d\r\n\r\n" % len(body) + body
        )

    with tcp_server(answer) as url:
        sender = HttpTransport(url, SERVER_KEY, SdkLogger(lambda line: None), outage_pause=60)
        sender.send([item(1)], SDK)
        sender.send([item(2)], SDK)
        assert len(seen) == 1
        up.set()
        sender.state._pause_until = time.monotonic()
        assert [result.status for result in sender.send([item(3)], SDK)] == [202]
        assert not sender.state.needs_probe()
        assert len(seen) == 2


@pytest.mark.skipif(not hasattr(os, "fork"), reason="needs fork")
def test_only_the_first_child_waits_when_the_sdk_drops_its_event() -> None:
    # A long time limit lets the first child end all its tries.
    script = """
import os, socket, mothtrap
from mothtrap._outage import SharedOutage
closed = socket.create_server(("127.0.0.1", 0))
url = f"http://127.0.0.1:{closed.getsockname()[1]}"
closed.close()
mothtrap.init(url=url, key="mts_" + "a" * 32, shutdown_timeout=30, logger=lambda line: None)
outage = SharedOutage()
outage.share()
for _ in range(3):
    child = os.fork()
    if child == 0:
        client = mothtrap.get_client()
        flush = client.flush_before_exit
        def flush_before_exit(limit):
            is_flushed = flush(limit)
            os.write(1, f"{limit} {is_flushed}\\n".encode())
            return is_flushed
        client.flush_before_exit = flush_before_exit
        mothtrap.capture_message("m")
        outage.finish_child(client)
        os._exit(0)
    os.waitpid(child, 0)
"""
    command = [sys.executable, "-W", "ignore", "-c", script]
    result = subprocess.run(command, capture_output=True, text=True, timeout=100, check=True)
    assert result.stdout.splitlines() == ["30 True", "0.0 False", "0.0 False"]

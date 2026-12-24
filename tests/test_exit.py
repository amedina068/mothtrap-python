"""Tests that no loss is silent: the lines of the exit and of a rate limit.

Each script runs in its own process against a fake server on 127.0.0.1.
"""

from __future__ import annotations

import socket
import subprocess
import sys
import threading
import time
from collections.abc import Callable
from typing import Any

import pytest

import mothtrap
from mothtrap import _fork
from mothtrap.transport import BackgroundWorker

from .conftest import ROOT, SERVER_KEY
from .test_outage import Clock, clock, drip, html, tcp_server
from .test_processes import mothtrap_server
from .test_transport import SDK, FakeHttp, Recorder, accepted, error, item, transport

__all__ = ["clock"]

STOPPED = "[mothtrap] The SDK stopped before it sent "


def lines_of(url: str, body: str, options: str = "shutdown_timeout=0.4") -> list[str]:
    script = f"import mothtrap, time\nmothtrap.init({url!r}, {SERVER_KEY!r}, {options})\n{body}\n"
    result = subprocess.run(
        [sys.executable, "-c", script], capture_output=True, text=True, timeout=60, cwd=ROOT
    )
    assert result.returncode == 0, result.stderr
    assert SERVER_KEY not in result.stderr
    return result.stderr.splitlines()


def reply(status: bytes, body: bytes = b"{}", headers: bytes = b"") -> Any:
    def answer(connection: socket.socket) -> None:
        connection.recv(65536)
        connection.sendall(
            b"HTTP/1.1 %s\r\n%sContent-Length: %d\r\n\r\n%s" % (status, headers, len(body), body)
        )

    return answer


def refusal(code: bytes) -> bytes:
    return b'{"error": {"code": "%s", "message": "Text."}}' % code


THREE = "for i in range(3): mothtrap.capture_message('one')"


@pytest.mark.parametrize(
    ("answer", "cause"),
    [
        (lambda connection: time.sleep(5), "that the send did not end in time"),
        (drip(b"HTTP/1.1 202 Accepted\r\nX-Slow: "), "that the send did not end in time"),
        (reply(b"503 Down", refusal(b"cannot_store")), "the answer 503 cannot_store"),
        (reply(b"522 Down"), "the answer 522"),
        (reply(b"200 OK", b"<html>"), "the answer 200, which is not from Mothtrap"),
        (reply(b"400 Bad", refusal(b"bad_batch")), "the answer 400 bad_batch"),
        (
            reply(b"429 Slow", refusal(b"rate_limited"), b"Retry-After: 60\r\n"),
            "the answer 429 rate_limited",
        ),
        (
            reply(b"429 Slow", refusal(b"rate_limited"), b"Retry-After: 1\r\n"),
            "the answer 429 rate_limited",
        ),
        (reply(b"401 No", refusal(b"invalid_key")), "the answer 401 invalid_key"),
    ],
)
def test_the_exit_tells_the_lost_events(
    answer: Callable[[socket.socket], None], cause: str
) -> None:
    with tcp_server(answer) as url:
        lines = lines_of(url, THREE)
    [line] = [line for line in lines if line.startswith(STOPPED)]
    assert line == (
        f"{STOPPED}3 events to 127.0.0.1. The cause is {cause}. The SDK does not send them later."
    )
    # A refusal that needs a correction of the app also has its own line.
    assert len(lines) == (2 if "400" in cause or "401" in cause else 1)


def test_a_refused_connection_at_the_exit() -> None:
    with socket.create_server(("127.0.0.1", 0)) as listener:
        port = listener.getsockname()[1]
    [line] = lines_of(f"http://127.0.0.1:{port}", "mothtrap.capture_message('one')")
    assert line.startswith(f"{STOPPED}1 event to 127.0.0.1. The cause is a network error (")
    assert "refused" in line


def test_an_exit_in_a_pause_tells_all_the_dropped_events() -> None:
    with tcp_server(reply(b"522 Down")) as url:
        lines = lines_of(url, f"{THREE}\nmothtrap.flush(10)\n{THREE}")
    assert len(lines) == 2
    assert "The SDK drops all events for 60 seconds." in lines[0]
    assert lines[1].startswith(f"{STOPPED}6 events to 127.0.0.1. The cause is the answer 522.")


def test_a_client_that_the_app_replaced_or_closed_tells_its_loss() -> None:
    with tcp_server(lambda connection: time.sleep(5)) as url:
        again = f"mothtrap.init({url!r}, {SERVER_KEY!r}, shutdown_timeout=0.4)"
        lines = lines_of(url, f"{THREE}\n{again}\nmothtrap.capture_message('one')")
        assert sorted(line[len(STOPPED) :][:8] for line in lines) == ["1 event ", "3 events"]
        lines = lines_of(url, f"{THREE}\nmothtrap.close(0.1)")
        assert [line[len(STOPPED) :][:8] for line in lines] == ["3 events"]


def test_a_good_exit_writes_nothing() -> None:
    body = accepted().body
    with tcp_server(reply(b"202 Accepted", body)) as url:
        assert lines_of(url, THREE, "") == []
        assert lines_of(url, f"{THREE}\nmothtrap.flush(10)\nmothtrap.close()", "") == []


def test_an_old_loss_is_not_in_the_line_of_the_exit() -> None:
    """The pause has its own line. After it, the server took a batch."""
    recorder = Recorder()
    http = FakeHttp(html(522), accepted(), error(501))
    sender = transport(http, recorder)
    worker = BackgroundWorker(sender, lambda: SDK, recorder.logger(), state=sender.state)

    def send(count: int) -> None:
        for number in range(count):
            worker.submit(item(number), 10)
        assert worker.flush(10)

    send(3)
    sender.state.resume()
    send(1)
    send(2)
    recorder.errors.clear()
    worker.close(10)
    [line] = recorder.errors
    assert "before it sent 2 events to errors.example.com. The cause is the answer 501." in line
    worker.report_unsent()
    assert len(recorder.errors) == 1


# A rate limit


def test_a_long_429_writes_one_line(clock: Clock) -> None:
    recorder = Recorder()
    sender = transport(FakeHttp(error(429, "rate_limited", retry_after="120")), recorder)
    sender.send([item(1), item(2)], SDK)
    for number in range(3, 9):
        sender.send([item(number)], SDK)
    assert recorder.errors == [
        "[mothtrap] The server errors.example.com limits the events. "
        "The cause is the answer 429 rate_limited. The SDK dropped 2 events. "
        "The SDK drops all events for 120 seconds."
    ]


def test_the_retries_of_a_429_write_one_line(clock: Clock) -> None:
    recorder = Recorder()
    short = error(429, "rate_limited", retry_after="2")
    sender = transport(FakeHttp(short, short, accepted()), recorder)
    sender.send([item(1)], SDK)
    assert recorder.waits == [2.0, 2.0]
    assert recorder.errors == [
        "[mothtrap] The server errors.example.com limits the events. "
        "The cause is the answer 429 rate_limited. The SDK drops all events for 2 seconds."
    ]
    # No retry is left: one more line for the loss of the batch.
    recorder.errors.clear()
    clock.now += 10
    sender = transport(FakeHttp(short, short, short, short), recorder)
    sender.send([item(1)], SDK)
    assert len(recorder.errors) == 2
    assert "The SDK dropped 1 event." in recorder.errors[1]


@pytest.mark.parametrize(
    ("header", "lines"),
    [("90:event:key", 1), ("90::key", 1), ("90:feedback:key", 0), ("0:event:key", 0)],
)
def test_a_rate_limit_entry_of_a_good_answer(clock: Clock, header: str, lines: int) -> None:
    recorder = Recorder()
    sender = transport(FakeHttp(accepted(mothtrap_rate_limits=header)), recorder)
    sender.send([item(1)], SDK)
    assert len(recorder.errors) == lines
    for line in recorder.errors:
        assert "The cause is a rate limit of the server. " in line
        assert "The SDK drops all events for 90 seconds." in line


# The key


@pytest.mark.parametrize("bad", ["\n", " ", "\t", "\x00", "\x7f", "\u2019"])
def test_a_key_with_a_bad_character_turns_the_sdk_off(bad: str) -> None:
    lines: list[str] = []
    key = SERVER_KEY[:20] + bad + SERVER_KEY[20:]
    client = mothtrap.init(
        "http://127.0.0.1:9", key, logger=lines.append, register_error_handlers=False
    )
    assert not client.is_enabled()
    assert mothtrap.capture_message("one") is None
    [line] = lines
    assert "The SDK is off." in line
    assert SERVER_KEY[4:20] not in line


@pytest.mark.parametrize("key", [SERVER_KEY, SERVER_KEY + "\nmore", "plain-secret\nmore"])
def test_no_log_line_has_the_key(key: str) -> None:
    """A transport that the app makes by hand has no check of the key."""
    recorder = Recorder()
    from mothtrap.transport import HttpTransport

    sender = HttpTransport(
        "http://127.0.0.1:9", key, recorder.logger(), max_retries=0, sleep=recorder.sleep
    )
    if "\n" in key:
        # http.client puts the full header into its error text.
        sender.send([item(1)], SDK)
        assert "Invalid header value" in recorder.errors[0]
    logger = recorder.logger()
    logger.hide(key)
    logger.error(f"one {key} two")
    logger.error(f"three {('Bearer ' + key).encode()!r} four")
    logger.debug(key)
    text = "\n".join(recorder.errors)
    assert "[Filtered]" in text
    assert key.split("\n")[0] not in text
    assert "more" not in text


def test_the_fork_hooks_give_a_clean_child() -> None:
    """The child has a new queue, new locks and no loss of the parent."""
    recorder = Recorder()
    gate = threading.Event()

    class Slow(FakeHttp):
        def post(self, *args: Any) -> Any:
            gate.wait(30)
            return super().post(*args)

    sender = transport(Slow(), recorder)
    worker = BackgroundWorker(sender, lambda: SDK, recorder.logger(), state=sender.state)
    for number in range(3):
        assert worker.submit(item(number), 10)
    old = (worker._lock, worker._queue, worker._thread, worker._report_lock, sender._stopped)
    # The function that Python calls in the child, while a thread holds a lock.
    with worker._lock:
        _fork._after_fork_in_child()
    new = (worker._lock, worker._queue, worker._thread, worker._report_lock, sender._stopped)
    assert not [pair for pair in zip(old, new, strict=True) if pair[0] is pair[1]]
    assert worker.pending == 0
    worker.report_unsent()
    assert recorder.errors == []
    gate.set()
    # The child sends its own events from its own thread.
    assert worker.submit(item(9), 10)
    assert worker.flush(10)

    # A transport that was stopped stays stopped.
    sender.stop()
    sender.after_fork()
    assert sender._stopped.is_set()


def test_a_closed_worker_tells_its_loss_at_the_end_of_its_thread() -> None:
    """A long process replaces its client. Then no exit handler tells the loss."""
    recorder = Recorder()
    gate = threading.Event()

    class Slow(FakeHttp):
        def post(self, *args: Any) -> Any:
            gate.wait(30)
            return super().post(*args)

    sender = transport(Slow(html(522)), recorder)
    worker = BackgroundWorker(sender, lambda: SDK, recorder.logger(), state=sender.state)
    worker.submit(item(1), 10)
    assert not worker.close(0)
    assert recorder.errors == []
    gate.set()
    assert worker.join(30)
    [line] = recorder.errors
    assert line.startswith(f"{STOPPED}1 event to errors.example.com. The cause is the answer 522")


def test_the_http_client_names_are_exports() -> None:
    """Without the list, ``mypy --strict`` refuses the import in an app."""
    from mothtrap import transport as module

    names = {"HttpClient", "HttpResponse", "NetworkError", "UrllibClient"}
    assert names <= set(module.__all__)
    assert all(hasattr(module, name) for name in module.__all__)


# A library can replace sys.excepthook after init()

REPLACED = "import sys\nsys.excepthook = lambda *args: None\n"


@pytest.mark.parametrize(
    ("body", "messages"),
    [
        (REPLACED + "raise ValueError('lost')", ["lost"]),
        (
            REPLACED
            + "error = ValueError('known')\nmothtrap.capture_exception(error)\nraise error",
            ["known"],
        ),
        (REPLACED + "raise KeyboardInterrupt", []),
        (REPLACED + "raise SystemExit(1)", []),
        # The user can call the hook of an interactive session many times.
        (REPLACED + "sys.ps1 = '>'\nraise ValueError('typed')", []),
        # A test runner keeps the last failure there, and does not replace the hook.
        ("import sys\nsys.last_value = sys.last_exc = ValueError('a test')", []),
        (
            "import sys\nbefore = sys.excepthook\n"
            "sys.excepthook = lambda *args: before(*args)\nraise ValueError('chained')",
            ["chained"],
        ),
    ],
)
def test_the_exit_captures_what_a_replaced_hook_did_not(body: str, messages: list[str]) -> None:
    with mothtrap_server() as (url, found):
        script = f"import mothtrap\nmothtrap.init({url!r}, {SERVER_KEY!r})\n{body}\n"
        subprocess.run([sys.executable, "-c", script], capture_output=True, timeout=60, cwd=ROOT)
    assert [event["exceptions"][0]["message"] for event in found] == messages
    for event in found:
        handled = event["exceptions"][0]["mechanism"]["handled"]
        assert handled is (messages == ["known"])


def test_no_thread_for_the_sdk_is_not_silent(monkeypatch: pytest.MonkeyPatch) -> None:
    def refuse(thread: threading.Thread) -> None:
        raise RuntimeError("can't start new thread")

    recorder = Recorder()
    sender = transport(FakeHttp(accepted()), recorder)
    worker = BackgroundWorker(sender, lambda: SDK, recorder.logger(), state=sender.state)
    assert worker.flush(1)
    with monkeypatch.context() as patch:
        patch.setattr(threading.Thread, "start", refuse)
        assert not worker.submit(item(1), 10)
        assert not worker.submit(item(2), 10)
        assert not worker.flush(1)
    assert recorder.errors == [
        "[mothtrap] The SDK cannot start its thread, so it sends no events. "
        "The cause is: can't start new thread."
    ]
    # The next event starts the thread.
    assert worker.submit(item(3), 10)
    assert worker.flush(5)


def test_close_tells_that_no_thread_could_start() -> None:
    body = """
import threading
def refuse(thread): raise RuntimeError("can't start new thread")
threading.Thread.start = refuse
mothtrap.capture_message("a")
print(mothtrap.flush(1), mothtrap.close(1))
"""
    script = f"import mothtrap\nmothtrap.init('http://127.0.0.1:1', {SERVER_KEY!r})\n{body}"
    result = subprocess.run(
        [sys.executable, "-c", script], capture_output=True, text=True, timeout=60, cwd=ROOT
    )
    assert result.stdout == "False False\n"
    lines = result.stderr.splitlines()
    assert len(lines) == 2
    assert lines[1].startswith(f"{STOPPED}1 event to 127.0.0.1. The cause is that the SDK cannot")

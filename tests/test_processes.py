"""Tests that the end of a server or of a child process loses no event.

Each script runs in its own process against a fake server on 127.0.0.1.
"""

from __future__ import annotations

import contextlib
import gzip
import json
import signal
import socket
import subprocess
import sys
import threading
import time
from collections.abc import Iterator
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

import pytest

import mothtrap
from mothtrap import api, transport
from mothtrap.integrations import multiprocessing as multiprocessing_integration
from mothtrap.transport import BackgroundWorker

from .conftest import ROOT, SERVER_KEY
from .test_outage import tcp_server
from .test_readme import EXAMPLES
from .test_transport import accepted

posix_only = pytest.mark.skipif(sys.platform == "win32", reason="needs POSIX signals and fork")


@contextlib.contextmanager
def mothtrap_server() -> Iterator[tuple[str, list[dict[str, Any]]]]:
    """A server that takes each event and keeps its data."""
    found: list[dict[str, Any]] = []

    class Handler(BaseHTTPRequestHandler):
        def do_POST(self) -> None:
            body = self.rfile.read(int(self.headers["Content-Length"]))
            if self.headers.get("Content-Encoding") == "gzip":
                body = gzip.decompress(body)
            found.extend(item["data"] for item in json.loads(body)["items"])
            answer = accepted()
            self.send_response(202)
            for name, value in answer.headers.items():
                self.send_header(name, value)
            self.send_header("Content-Length", str(len(answer.body)))
            self.end_headers()
            self.wfile.write(answer.body)

        def log_message(self, format: str, *args: Any) -> None:
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    try:
        yield f"http://127.0.0.1:{server.server_port}", found
    finally:
        server.shutdown()
        server.server_close()


def run(tmp_path: Path, script: str, url: str) -> subprocess.CompletedProcess[str]:
    path = tmp_path / "app.py"
    start = f"mothtrap.init({url!r}, {SERVER_KEY!r}, shutdown_timeout=1.0)"
    path.write_text(script.replace("INIT", start), encoding="utf-8")
    return subprocess.run(
        [sys.executable, "-W", "ignore", str(path)],
        capture_output=True,
        text=True,
        timeout=60,
        cwd=ROOT,
    )


def messages(found: list[dict[str, Any]]) -> list[str]:
    return sorted(
        event["exceptions"][0]["message"]
        if "exceptions" in event
        else event["message"]["formatted"]
        for event in found
    )


# uvicorn stops this way: the shutdown of the lifespan, then the signal with its default
# action. The process then runs no exit handler.
ASGI_SERVER = """
import asyncio, atexit, os, signal, time

# Python calls this one after the exit handlers of the SDK.
atexit.register(lambda: print("exit %.2f" % (time.monotonic() - started), flush=True))
import mothtrap
from mothtrap.integrations.asgi import MothtrapASGIMiddleware

INIT

async def app(scope, receive, send):
    if scope["type"] == "lifespan":
        await receive()
        await send({"type": "lifespan.shutdown.complete"})
    else:
        raise ValueError("last request")

async def receive():
    return {"type": "lifespan.shutdown"}

async def send(message):
    print(message["type"], "%.2f" % (time.monotonic() - started), flush=True)

async def main():
    server = MothtrapASGIMiddleware(app)
    try:
        await server({"type": "http", "headers": []}, receive, send)
    except ValueError:
        pass
    global started
    started = time.monotonic()
    ticks = asyncio.create_task(tick())
    await server({"type": "lifespan"}, receive, send)
    ticks.cancel()

async def tick():
    while True:
        await asyncio.sleep(0.1)
        print("tick", flush=True)

asyncio.run(main())
if WITH_SIGNAL:
    os.kill(os.getpid(), signal.SIGTERM)
    time.sleep(10)
"""


@posix_only
def test_a_server_that_ends_with_sigterm_sends_the_last_events(tmp_path: Path) -> None:
    with mothtrap_server() as (url, found):
        result = run(tmp_path, ASGI_SERVER.replace("WITH_SIGNAL", "True"), url)
    assert result.returncode == -signal.SIGTERM, result.stderr
    assert messages(found) == ["last request"]
    assert "lifespan.shutdown.complete" in result.stdout


@posix_only
@pytest.mark.parametrize("end", ["signal", "exit"])
def test_a_server_stops_in_time_when_mothtrap_hangs(tmp_path: Path, end: str) -> None:
    """The lifespan and the exit handler share one time limit. The event loop runs on."""
    script = ASGI_SERVER.replace("WITH_SIGNAL", str(end == "signal"))

    def hang(connection: socket.socket) -> None:
        time.sleep(20)

    with tcp_server(hang) as url:
        result = run(tmp_path, script, url)
    assert result.returncode == (-signal.SIGTERM if end == "signal" else 0), result.stderr
    [done] = [line for line in result.stdout.splitlines() if line.startswith("lifespan")]
    assert 0.8 < float(done.split()[1]) < 1.8
    assert result.stdout.count("tick") >= 5
    if end == "exit":
        # Without the shared limit, the exit needs more than 2 seconds.
        [last] = [line for line in result.stdout.splitlines() if line.startswith("exit")]
        assert float(last.split()[1]) < 1.9
    assert result.stderr.count("The SDK stopped before it sent 1 event") == 1


CHILDREN = """
import multiprocessing, sys
import mothtrap

INIT

def crash():
    raise ValueError("crash")

def leave():
    sys.exit(3)

def capture():
    mothtrap.capture_message("message")

if __name__ == "__main__":
    mothtrap.capture_message("parent")
    context = multiprocessing.get_context(METHOD)
    codes = []
    for target in TARGETS:
        process = context.Process(target=target)
        process.start()
        process.join()
        codes.append(process.exitcode)
    print(codes)
"""


def children(method: str, targets: str) -> str:
    return CHILDREN.replace("METHOD", repr(method)).replace("TARGETS", targets)


METHODS = ["spawn"] if sys.platform == "win32" else ["fork", "spawn", "forkserver"]


@pytest.mark.parametrize("method", METHODS)
def test_a_child_process_sends_its_events_one_time(tmp_path: Path, method: str) -> None:
    with mothtrap_server() as (url, found):
        result = run(tmp_path, children(method, "(crash, leave, capture)"), url)
    assert result.stdout.strip() == "[1, 3, 0]", result.stderr
    assert messages(found) == ["crash", "message", "parent"]
    [crash] = [event for event in found if "exceptions" in event]
    assert crash["exceptions"][0]["mechanism"] == {"type": "multiprocessing", "handled": False}
    # Python still prints the traceback.
    assert "ValueError: crash" in result.stderr


@pytest.mark.parametrize("method", METHODS)
def test_a_child_process_waits_one_time_when_mothtrap_hangs(tmp_path: Path, method: str) -> None:
    script = """
import multiprocessing, time
import mothtrap

INIT

def child(started):
    mothtrap.capture_message("one")
    started.value = time.monotonic()

if __name__ == "__main__":
    mothtrap.capture_message("parent")
    context = multiprocessing.get_context(METHOD)
    started = context.Value("d")
    process = context.Process(target=child, args=(started,))
    process.start()
    process.join()
    print(process.exitcode, time.monotonic() - started.value)
"""
    with tcp_server(lambda connection: time.sleep(20)) as url:
        result = run(tmp_path, script.replace("METHOD", repr(method)), url)
    code, seconds = result.stdout.split()
    assert code == "0", result.stderr
    assert 0.9 < float(seconds) < 1.9
    # One line of the child and one line of the parent.
    assert result.stderr.count("The SDK stopped before it sent 1 event") == 2


def test_a_child_that_starts_the_sdk_itself_sends_its_events(tmp_path: Path) -> None:
    script = """
import multiprocessing
import mothtrap

def child():
    INIT
    mothtrap.capture_message("child")

if __name__ == "__main__":
    process = multiprocessing.get_context(METHOD).Process(target=child)
    process.start()
    process.join()
"""
    for method in METHODS:
        with mothtrap_server() as (url, found):
            result = run(tmp_path, script.replace("METHOD", repr(method)), url)
        assert (method, messages(found)) == (method, ["child"]), result.stderr


def test_an_error_of_a_process_pool_can_go_from_the_parent(tmp_path: Path) -> None:
    script = """
from concurrent.futures import ProcessPoolExecutor
import mothtrap

INIT

def job():
    try:
        raise ValueError("job")
    except ValueError as error:
        mothtrap.capture_exception(error)
        raise

if __name__ == "__main__":
    with ProcessPoolExecutor(1) as pool:
        try:
            pool.submit(job).result()
        except ValueError as error:
            assert mothtrap.capture_exception(error) is not None
"""
    with mothtrap_server() as (url, found):
        result = run(tmp_path, script, url)
    assert result.returncode == 0, result.stderr
    assert messages(found) == ["job", "job"]


THREADS = """
import multiprocessing, threading, time
import mothtrap

INIT

def work():
    time.sleep(0.5)
    mothtrap.capture_message("thread")
    # A server on another computer needs some time.
    time.sleep(1.0)

def child():
    mothtrap.capture_message("target")
    threading.Thread(target=work).start()

if __name__ == "__main__":
    process = multiprocessing.get_context(METHOD).Process(target=child)
    process.start()
    process.join()
    print(process.exitcode)
"""


@pytest.mark.parametrize("method", METHODS)
def test_the_threads_of_a_child_can_still_capture(tmp_path: Path, method: str) -> None:
    """Python 3.12 and earlier call the finalizers before the end of these threads."""
    with mothtrap_server() as (url, found):
        result = run(tmp_path, THREADS.replace("METHOD", repr(method)), url)
    assert (result.stdout.strip(), result.stderr) == ("0", "")
    assert messages(found) == ["target", "thread"]


POOL = """
import multiprocessing
import mothtrap

INIT

SNIPPET

def job(number):
    mothtrap.capture_message(f"job {number}")
    return number

if __name__ == "__main__":
    with multiprocessing.get_context(METHOD).Pool(2) as pool:
        assert pool.map(job, range(4)) == [0, 1, 2, 3]
"""


@posix_only
@pytest.mark.parametrize("method", METHODS)
def test_the_signal_example_of_the_readme_with_a_pool(tmp_path: Path, method: str) -> None:
    [snippet] = [code for code in EXAMPLES if "SIGTERM" in code]
    script = POOL.replace("SNIPPET", snippet).replace("METHOD", repr(method))
    for _ in range(3):
        with mothtrap_server() as (url, found):
            result = run(tmp_path, script, url)
        assert (result.returncode, result.stderr) == (0, "")
        # The end of the pool stops the workers. The example sends their events first.
        assert len(found) == 4


@posix_only
def test_the_signal_example_of_the_readme_in_a_script(tmp_path: Path) -> None:
    [snippet] = [code for code in EXAMPLES if "SIGTERM" in code]
    script = f"""
import os, time
import mothtrap

INIT

{snippet}

mothtrap.capture_message("last")
os.kill(os.getpid(), signal.SIGTERM)
time.sleep(10)
"""
    with mothtrap_server() as (url, found):
        result = run(tmp_path, script, url)
    assert (result.returncode, result.stderr) == (-signal.SIGTERM, "")
    assert messages(found) == ["last"]

    # Linux ignores the signal in the process 1 of a container.
    first = script.replace("os.kill(", "signal.raise_signal = lambda number: None\nos.kill(")
    with mothtrap_server() as (url, found):
        result = run(tmp_path, first, url)
    assert (result.returncode, result.stderr) == (128 + signal.SIGTERM, "")
    assert messages(found) == ["last"]


@pytest.mark.parametrize("error", [SystemExit(143), KeyboardInterrupt()])
def test_a_signal_handler_that_raises_in_the_exit_writes_no_traceback(
    sdk: mothtrap.MemoryTransport, monkeypatch: pytest.MonkeyPatch, error: BaseException
) -> None:
    """Python prints an exception of an exit handler, with the frames of the SDK."""
    mothtrap.capture_message("one")

    def interrupted(*args: Any) -> bool:
        raise error

    with monkeypatch.context() as patch:
        patch.setattr(BackgroundWorker, "flush", interrupted)
        multiprocessing_integration._end_child()
        api._shutdown()
        patch.setattr(BackgroundWorker, "report_unsent", interrupted)
        transport._report_all()


def test_the_end_of_a_child_does_nothing_with_an_empty_queue(
    sdk: mothtrap.MemoryTransport, monkeypatch: pytest.MonkeyPatch
) -> None:
    calls: list[str] = []
    monkeypatch.setattr(BackgroundWorker, "flush", lambda *args: calls.append("flush"))
    monkeypatch.setattr(BackgroundWorker, "report_unsent", lambda *args: calls.append("report"))
    multiprocessing_integration._end_child()
    monkeypatch.undo()
    assert calls == []

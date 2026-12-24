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

from .conftest import ROOT, SERVER_KEY
from .test_outage import tcp_server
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


def run(tmp_path: Path, script: str, url: str) -> tuple[subprocess.CompletedProcess[str], float]:
    path = tmp_path / "app.py"
    start = f"mothtrap.init({url!r}, {SERVER_KEY!r}, shutdown_timeout=1.0)"
    path.write_text(script.replace("INIT", start), encoding="utf-8")
    started = time.monotonic()
    result = subprocess.run(
        [sys.executable, "-W", "ignore", str(path)],
        capture_output=True,
        text=True,
        timeout=60,
        cwd=ROOT,
    )
    return result, time.monotonic() - started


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
import asyncio, os, signal, time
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
        result, _ = run(tmp_path, ASGI_SERVER.replace("WITH_SIGNAL", "True"), url)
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
        result, seconds = run(tmp_path, script, url)
    assert result.returncode == (-signal.SIGTERM if end == "signal" else 0), result.stderr
    [done] = [line for line in result.stdout.splitlines() if line.startswith("lifespan")]
    assert 0.8 < float(done.split()[1]) < 1.8
    assert result.stdout.count("tick") >= 5
    # Without the shared limit, the exit needs more than 2 seconds.
    assert seconds < 1.0 + 0.9 + start_time(), result.stderr
    assert result.stderr.count("The SDK stopped before it sent 1 event") == 1


def start_time() -> float:
    started = time.monotonic()
    subprocess.run(
        [sys.executable, "-c", "import asyncio, mothtrap.integrations.asgi"], check=True, cwd=ROOT
    )
    return time.monotonic() - started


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
        result, _ = run(tmp_path, children(method, "(crash, leave, capture)"), url)
    assert result.stdout.strip() == "[1, 3, 0]", result.stderr
    assert messages(found) == ["crash", "message", "parent"]
    [crash] = [event for event in found if "exceptions" in event]
    assert crash["exceptions"][0]["mechanism"] == {"type": "multiprocessing", "handled": False}
    # Python still prints the traceback.
    assert "ValueError: crash" in result.stderr


@pytest.mark.parametrize("method", METHODS)
def test_a_child_process_waits_one_time_when_mothtrap_hangs(tmp_path: Path, method: str) -> None:
    with tcp_server(lambda connection: time.sleep(20)) as url:
        script = children(method, "(capture,)").replace(
            "process.start()", "process.start(); import time; started = time.monotonic()"
        )
        script = script.replace(
            "process.join()", "process.join(); print('%.2f' % (time.monotonic() - started))"
        )
        result, _ = run(tmp_path, script, url)
    lines = result.stdout.splitlines()
    assert lines[-1] == "[0]", result.stderr
    assert float(lines[0]) < 1.0 + 0.9 + start_time() * 2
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
            result, _ = run(tmp_path, script.replace("METHOD", repr(method)), url)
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
        result, _ = run(tmp_path, script, url)
    assert result.returncode == 0, result.stderr
    assert messages(found) == ["job", "job"]

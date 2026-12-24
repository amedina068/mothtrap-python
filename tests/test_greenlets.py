"""Tests with gevent, which replaces the threads of Python by greenlets.

gunicorn with ``--preload`` imports the app first, so ``init()`` runs before gevent
replaces the locks, the queues and the threads. A greenlet that waits for a native
lock or queue stops the full process. Each test runs the app in its own process.
"""

from __future__ import annotations

import gzip
import json
import os
import socket
import ssl
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.request
from collections.abc import Iterator
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

import pytest

from .conftest import SERVER_KEY
from .test_tls import CERTIFICATE

pytest.importorskip("gevent")
pytest.importorskip("gunicorn")

APP = """
import logging, os
import mothtrap
from mothtrap import transport
from mothtrap.integrations.wsgi import MothtrapWSGIMiddleware

transport.WORKER_MAX_SECONDS = 0.3
mothtrap.init(os.environ["TEST_URL"], os.environ["TEST_KEY"], max_retry_wait=60, timeout=10)
if os.environ["TEST_EARLY"]:
    # The process that forks has a background thread too.
    mothtrap.capture_message("early")
    mothtrap.flush(10)

def site(environ, start_response):
    if environ["PATH_INFO"] == "/ok":
        start_response("200 OK", [])
        return [b"ok"]
    raise ValueError(environ["PATH_INFO"])

app = MothtrapWSGIMiddleware(site)
"""


class Mothtrap(ThreadingHTTPServer):
    """A server on 127.0.0.1 that takes each event, or refuses each one with a long wait."""

    daemon_threads = True

    def __init__(self, tls: bool = False, busy: bool = False, slow: float = 0) -> None:
        super().__init__(("127.0.0.1", 0), Handler)
        self.busy = busy
        self.slow = slow
        self.requests = 0
        self.messages: list[str] = []
        self.changed = threading.Condition()
        self.url = f"http://127.0.0.1:{self.server_port}"
        if tls:
            context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
            context.load_cert_chain(CERTIFICATE)
            self.socket = context.wrap_socket(self.socket, server_side=True)
            self.url = f"https://localhost:{self.server_port}"

    def handle_error(self, request: Any, client_address: Any) -> None:
        pass

    def wait_for(self, count: int) -> list[str]:
        with self.changed:
            self.changed.wait_for(lambda: len(self.messages) >= count, timeout=30)
            return sorted(self.messages)


class Handler(BaseHTTPRequestHandler):
    server: Mothtrap

    def do_POST(self) -> None:
        body = self.rfile.read(int(self.headers["Content-Length"]))
        if self.headers.get("Content-Encoding") == "gzip":
            body = gzip.decompress(body)
        items = json.loads(body)["items"]
        answer: dict[str, Any] = {"items": [{"status": "accepted"} for _ in items]}
        with self.server.changed:
            self.server.requests += 1
            if not self.server.busy:
                for item in items:
                    event = item["data"]
                    found = event.get("exceptions") or [{}]
                    message = event.get("message") or {}
                    self.server.messages.append(message.get("formatted") or found[0]["message"])
            first = self.server.requests == 1
            self.server.changed.notify_all()
        if not first:
            time.sleep(self.server.slow)
        data = json.dumps(answer).encode()
        self.send_response(503 if self.server.busy else 202)
        if self.server.busy:
            self.send_header("Retry-After", "12")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def log_message(self, *args: Any) -> None:
        pass


@pytest.fixture
def mothtrap_server(request: pytest.FixtureRequest) -> Iterator[Mothtrap]:
    server = Mothtrap(**getattr(request, "param", {}))
    threading.Thread(target=server.serve_forever, daemon=True).start()
    yield server
    server.shutdown()
    server.server_close()


class Gunicorn:
    def __init__(self, folder: Path, server: Mothtrap, *args: str, early: bool = False) -> None:
        (folder / "shop.py").write_text(APP, encoding="utf-8")
        with socket.socket() as free:
            free.bind(("127.0.0.1", 0))
            self.port = free.getsockname()[1]
        env = {
            "PATH": "/usr/bin:/bin",
            "HOME": str(folder),
            "PYTHONPATH": os.pathsep.join([str(folder), os.environ.get("PYTHONPATH", "")]),
            "SSL_CERT_FILE": str(CERTIFICATE),
            "TEST_URL": server.url,
            "TEST_KEY": SERVER_KEY,
            "TEST_EARLY": "1" if early else "",
        }
        self.log = folder / "gunicorn.log"
        with self.log.open("wb") as log:
            self.process = subprocess.Popen(
                [
                    *(sys.executable, "-m", "gunicorn", "-b", f"127.0.0.1:{self.port}"),
                    *("--timeout", "120", "--graceful-timeout", "5", *args, "shop:app"),
                ],
                cwd=folder,
                env=env,
                stdout=log,
                stderr=log,
            )

    def get(self, path: str, timeout: float = 15) -> int:
        try:
            url = f"http://127.0.0.1:{self.port}{path}"
            with urllib.request.urlopen(url, timeout=timeout) as answer:
                return int(answer.status)
        except urllib.error.HTTPError as error:
            return error.code

    def wait(self) -> None:
        limit = time.monotonic() + 60
        while time.monotonic() < limit and self.process.poll() is None:
            try:
                assert self.get("/ok") == 200
                return
            except OSError:
                time.sleep(0.1)
        pytest.fail("gunicorn did not start:\n" + self.log.read_text())

    def __enter__(self) -> Gunicorn:
        try:
            self.wait()
        except BaseException:
            self.process.kill()
            self.process.wait()
            raise
        return self

    def __exit__(self, *args: object) -> None:
        self.process.terminate()
        try:
            self.process.wait(30)
        finally:
            self.process.kill()
            self.process.wait()


def errors(gunicorn: Gunicorn, count: int) -> list[int | str]:
    """Sends ``count`` requests at the same time. Each one raises in the app."""
    results: list[int | str] = []

    def get(number: int) -> None:
        try:
            results.append(gunicorn.get(f"/{number}"))
        except OSError as error:
            results.append(repr(error))

    threads = [threading.Thread(target=get, args=(number,)) for number in range(count)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    return results


@pytest.mark.parametrize("early", [False, True], ids=["", "early"])
@pytest.mark.parametrize("preload", [False, True], ids=["", "preload"])
@pytest.mark.parametrize("worker", ["gevent", "gthread"])
def test_gunicorn_sends_the_errors_and_answers(
    tmp_path: Path, mothtrap_server: Mothtrap, worker: str, preload: bool, early: bool
) -> None:
    args = ["-k", worker, "--threads", "4"] + (["--preload"] if preload else [])
    with Gunicorn(tmp_path, mothtrap_server, *args, early=early) as gunicorn:
        assert errors(gunicorn, 5) == [500] * 5
        assert gunicorn.get("/ok") == 200
        expected = [f"/{number}" for number in range(5)] + (["early"] if early else [])
        assert mothtrap_server.wait_for(len(expected)) == expected
        # The background thread waits for the next event now.
        assert errors(gunicorn, 1) == [500]
        assert gunicorn.get("/ok") == 200


def test_gunicorn_that_patches_before_the_fork(tmp_path: Path, mothtrap_server: Mothtrap) -> None:
    """The background greenlet of the first process is then in the child too."""
    config = tmp_path / "patch.py"
    config.write_text("from gevent import monkey\nmonkey.patch_all()\n", encoding="utf-8")
    args = ["-k", "gevent", "--preload", "-c", str(config)]
    with Gunicorn(tmp_path, mothtrap_server, *args, early=True) as gunicorn:
        assert errors(gunicorn, 5) == [500] * 5
        assert mothtrap_server.wait_for(6) == ["/0", "/1", "/2", "/3", "/4", "early"]
        assert gunicorn.get("/ok") == 200


@pytest.mark.parametrize("mothtrap_server", [{"tls": True, "slow": 8}], indirect=True)
def test_a_slow_answer_over_https_does_not_stop_the_greenlets(
    tmp_path: Path, mothtrap_server: Mothtrap
) -> None:
    """The answer comes after 8 seconds. The client waits 4 seconds at most."""
    args = ["-k", "gevent", "--preload"]
    # The first process sends an event, so its TLS context is from before the patch.
    with Gunicorn(tmp_path, mothtrap_server, *args, early=True) as gunicorn:
        assert errors(gunicorn, 2) == [500] * 2
        assert mothtrap_server.wait_for(3) == ["/0", "/1", "early"]
        assert gunicorn.get("/ok", timeout=4) == 200


@pytest.mark.parametrize("mothtrap_server", [{"busy": True}], indirect=True)
def test_a_wait_for_a_retry_does_not_stop_the_greenlets(
    tmp_path: Path, mothtrap_server: Mothtrap
) -> None:
    """The server asks for a wait of 12 seconds. The client waits 6 seconds at most."""
    with Gunicorn(tmp_path, mothtrap_server, "-k", "gevent", "--preload") as gunicorn:
        assert errors(gunicorn, 2) == [500] * 2
        with mothtrap_server.changed:
            assert mothtrap_server.changed.wait_for(lambda: mothtrap_server.requests, timeout=30)
        # The greenlet of the SDK starts its wait in this time.
        for _ in range(10):
            assert gunicorn.get("/ok", timeout=6) == 200
            time.sleep(0.1)


LATE = """
import faulthandler, logging, sys
import gevent
from gevent import monkey
faulthandler.dump_traceback_later(40, exit=True)
import mothtrap
seen = []
def before_send(event, hint):
    gevent.sleep(0)  # A hook can let the other greenlets run.
    return event
memory = mothtrap.MemoryTransport()
mothtrap.init(transport=memory, logging_event_level=logging.ERROR, before_send=before_send)
log = logging.getLogger("shop")
log.addHandler(logging.NullHandler())
if EARLY:
    log.error("early")
if not FLUSHED:
    pass
elif not mothtrap.flush(10):
    print("NO FLUSH")
monkey.patch_all()

def work(number):
    for _ in range(3):
        log.error("late %s", number)
        gevent.sleep(0)

for round in range(3):
    gevent.joinall([gevent.spawn(work, number) for number in range(5)])
    if not mothtrap.flush(10):
        print("NO FLUSH")
print(len(memory.events))
mothtrap.close(10)
"""


@pytest.mark.parametrize(
    ("early", "flushed"), [(False, False), (True, True), (True, False)], ids=["", "sent", "waits"]
)
def test_a_patch_after_the_init_stops_no_greenlet(early: bool, flushed: bool) -> None:
    script = LATE.replace("EARLY", str(early)).replace("FLUSHED", str(flushed))
    result = subprocess.run(
        [sys.executable, "-W", "ignore", "-c", script], capture_output=True, text=True, timeout=90
    )
    assert result.returncode == 0, result.stderr[-3000:]
    assert result.stdout == f"{45 + early}\n"
    assert result.stderr == ""


FORK = """
from gevent import monkey
monkey.patch_all()
import faulthandler, os, sys
faulthandler.dump_traceback_later(40, exit=True)
import gevent
import mothtrap
from mothtrap import transport
transport.WORKER_MAX_SECONDS = 0.3
memory = mothtrap.MemoryTransport()
mothtrap.init(transport=memory)
mothtrap.capture_message("parent")
gevent.sleep(0.01)  # The background greenlet has the event in its batch now.
pid = os.fork()
name = "parent" if pid else "child"
gevent.sleep(1)
if not pid:
    mothtrap.capture_message("child")
mothtrap.close(10)
found = [event["message"]["formatted"] for event in memory.events]
gevent.sleep(0.1)
if pid:
    os.waitpid(pid, 0)
print(name, found, flush=True)
if not pid:
    os._exit(0)
"""


def test_a_child_does_not_send_the_batch_of_a_copied_greenlet() -> None:
    result = subprocess.run(
        [sys.executable, "-W", "ignore", "-c", FORK], capture_output=True, text=True, timeout=90
    )
    assert result.returncode == 0, result.stderr[-3000:]
    assert result.stdout == "child ['child']\nparent ['parent']\n"
    assert result.stderr == ""


LOCKS = """
import threading
import mothtrap
from gevent import monkey
client = mothtrap.init("http://127.0.0.1:9", KEY, logger=lambda line: None)
monkey.patch_all()
mothtrap.capture_message("one")
worker = client._worker
stopped = worker._transport._stopped
for lock in (worker._lock, worker._report_lock, client.state._lock, stopped):
    kind = threading.Event if lock is stopped else threading.Lock
    print(isinstance(lock, kind))
"""


def test_the_sdk_keeps_no_native_lock_after_a_patch() -> None:
    script = LOCKS.replace("KEY", repr(SERVER_KEY))
    result = subprocess.run(
        [sys.executable, "-W", "ignore", "-c", script], capture_output=True, text=True, timeout=90
    )
    assert result.returncode == 0, result.stderr[-3000:]
    assert result.stdout == "True\n" * 4


NATIVE = """
import mothtrap
from gevent import monkey
class Transport(mothtrap.MemoryTransport):
    def send(self, items, sdk):
        # The app logs on the background thread, for example in a __del__ method.
        inside.append(mothtrap.capture_message("inside"))
        inside.append(mothtrap.flush(0))
        return super().send(items, sdk)
inside = []
memory = Transport()
mothtrap.init(transport=memory)
mothtrap.capture_message("before")
monkey.patch_all()
assert mothtrap.flush(10)
print(inside, len(memory.events))
"""


def test_a_native_thread_keeps_its_mark_after_a_patch() -> None:
    result = subprocess.run(
        [sys.executable, "-W", "ignore", "-c", NATIVE], capture_output=True, text=True, timeout=90
    )
    assert result.returncode == 0, result.stderr[-3000:]
    assert result.stdout == "[None, False] 1\n"

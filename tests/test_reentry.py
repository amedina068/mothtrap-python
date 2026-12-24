"""Tests that code of the app can enter the SDK at each moment, on each thread.

The garbage collector and a signal can run code of the app between two steps of
the SDK, also while the SDK holds a lock. A ``__del__`` that logs is enough, and
asyncio has one: "Task exception was never retrieved". Each script runs in its own
process, because a fault here is a hang or a segmentation fault.
"""

from __future__ import annotations

import contextvars
import gc
import os
import subprocess
import sys
import threading
from typing import Any

import pytest

import mothtrap
from mothtrap import _collector, _logger, scope
from mothtrap._logger import SdkLogger
from mothtrap._marks import Marks
from mothtrap.transport import BackgroundWorker, SendResult

from .conftest import ROOT, SERVER_KEY
from .test_transport import SDK

# After each acquire of a lock of the SDK or of ``threading``, a ``__del__`` of the app
# enters the SDK on the thread that holds the lock. The object has no reference cycle,
# so its ``__del__`` runs at once, also when another thread runs the collector.
LOCKS = """
import faulthandler, itertools, logging, threading
faulthandler.dump_traceback_later(60, exit=True)
turns = itertools.count()
real_lock = threading.Lock
state = threading.local()
entries = []

class Garbage:
    def __del__(self):
        entries.append(name())
        enter()

def name():
    # A thread that starts now has no name yet.
    return getattr(threading._active.get(threading.get_ident()), "name", "new")

def is_turn():
    return name() == "mothtrap-worker" or next(turns) % EVERY == 0

class Lock:
    def __init__(self):
        self.real = real_lock()
        self.locked = self.real.locked
        self.release = self.real.release
    def acquire(self, blocking=True, timeout=-1):
        found = self.real.acquire(blocking, timeout)
        if found and armed and not getattr(state, "inside", False) and is_turn():
            state.inside = True
            Garbage()
            state.inside = False
        return found
    def __enter__(self):
        return self.acquire()
    def __exit__(self, *args):
        self.release()

armed = False
threading.Lock = Lock
import mothtrap
from mothtrap.integrations.logging import MothtrapHandler
log = logging.getLogger("shop")
log.addHandler(logging.NullHandler())
"""

ENTRIES = {
    "log": "log.error('not closed')",
    "scope": "mothtrap.set_tag('a', 1); mothtrap.add_breadcrumb('b'); mothtrap.set_tag('c', Bad())",
    "flush": "mothtrap.flush(0)",
    "close": "mothtrap.close(0)",
    "init": "start()",
}


def run(script: str, **env: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [sys.executable, "-c", script],
        env={**os.environ, **env},
        capture_output=True,
        text=True,
        timeout=120,
        cwd=ROOT,
    )


@pytest.mark.parametrize("entry", ENTRIES)
@pytest.mark.parametrize("server", ["memory", "refused"])
def test_the_app_can_enter_the_sdk_while_it_holds_a_lock(entry: str, server: str) -> None:
    where = (
        "transport=mothtrap.MemoryTransport()"
        if server == "memory"
        else f"url='http://127.0.0.1:9', key={SERVER_KEY!r}, max_retry_wait=0.1"
    )
    # A client that closes at each lock never sends, so these two entries come less often.
    every = "7" if entry in ("close", "init") else "1"
    result = run(
        LOCKS.replace("EVERY", every)
        + f"""
class Bad:
    def __str__(self):
        raise RuntimeError("no text")

def start():
    mothtrap.init({where}, logging_event_level=logging.ERROR, logger=lambda line: None,
        shutdown_timeout=0.2)

def enter():
    {ENTRIES[entry]}

def app():
    for number in range(12):
        if mothtrap.get_client() is None:
            start()
        log.error("one %s", number)
        mothtrap.set_tag("c", Bad())
        mothtrap.flush(0.2)

start()
armed = True
threads = [threading.Thread(target=app, name="app") for _ in range(3)]
for thread in threads:
    thread.start()
for thread in threads:
    thread.join()
start()
app()
mothtrap.close(0.2)
print("names", sorted(set(entries)))
"""
    )
    assert result.returncode == 0, result.stderr[-3000:]
    # The app entered on the thread of the SDK and on its own threads.
    assert "mothtrap-worker" in result.stdout
    assert "'app'" in result.stdout


def test_a_second_log_call_returns_after_a_collection_on_the_worker() -> None:
    """Only the lock of the worker runs the collector, and only on its own thread."""
    result = run(
        """
import faulthandler, gc, logging, threading
faulthandler.dump_traceback_later(20, exit=True)
import mothtrap
log = logging.getLogger("shop")
log.addHandler(logging.NullHandler())
client = mothtrap.init(transport=mothtrap.MemoryTransport(), logging_event_level=logging.ERROR)

class Leaky:
    def __init__(self):
        self.me = self
    def __del__(self):
        print("DEL", threading.current_thread().name, flush=True)
        log.error("not closed")

worker = client._worker
real = worker._lock

class Lock:
    def __enter__(self):
        real.acquire()
        if threading.current_thread().name == "mothtrap-worker":
            gc.collect()
    def __exit__(self, *args):
        real.release()

worker._lock = Lock()
gc.disable()
Leaky()
log.error("one")
mothtrap.flush(1)
log.error("two")
print("BACK", mothtrap.flush(5))
"""
    )
    assert result.returncode == 0, result.stderr[-3000:]
    assert result.stdout.split("\n")[:2] == ["DEL mothtrap-worker", "BACK True"]


STRESS = """
import asyncio, contextvars, faulthandler, gc, logging, sys
faulthandler.enable()
faulthandler.dump_traceback_later(100, exit=True)
import mothtrap
log = logging.getLogger("shop")
log.setLevel(logging.INFO)
log.addHandler(logging.NullHandler())
memory = mothtrap.MemoryTransport()
mothtrap.init(transport=memory, logging_event_level=LEVEL, context_lines=0)

class Leaky:
    def __init__(self):
        self.me = self
    def __del__(self):
        log.error("not closed")

def step(number, others):
    # The next collection comes after 2 to 61 new objects. So the collector runs
    # at each place of the step, also inside the C code of ContextVar.set().
    gc.collect(0)
    Leaky()
    gc.set_threshold(2 + number % 60, 1000000, 1000000)
    for var in others:
        var.set(number)
    log.error("one")

async def task(number, others):
    step(number, others)

async def tasks(others):
    mothtrap.set_tag("a", 1)
    for number in range(60):
        await asyncio.create_task(task(number, others))

def steps(others):
    for number in range(60):
        step(number, others)

gc.collect()
gc.freeze()
for number in range(ROUNDS):
    # An app and its libraries have context variables too. The faults depend on
    # their hash values, so each round has new ones.
    others = [contextvars.ContextVar(f"{number}-{index}") for index in range(20)]
    if ASYNCIO:
        asyncio.run(tasks(others))
    else:
        contextvars.Context().run(steps, others)
    mothtrap.flush(5)
    memory.clear()
print("END")
"""


@pytest.mark.parametrize("in_asyncio", [False, True], ids=["thread", "asyncio"])
@pytest.mark.parametrize("level", ["logging.ERROR", "None"], ids=["events", "breadcrumbs"])
def test_a_del_that_logs_never_crashes_the_interpreter(level: str, in_asyncio: bool) -> None:
    script = STRESS.replace("LEVEL", level).replace("ROUNDS", "30")
    # The debug allocator overwrites free memory, so a wrong read always shows.
    result = run(script.replace("ASYNCIO", str(in_asyncio)), PYTHONMALLOC="debug")
    assert result.returncode == 0, result.stderr[-3000:]
    assert result.stdout == "END\n"


# The rules that the two tests above depend on.


class Transport:
    def __init__(self) -> None:
        self.sent = 0
        self.stops = 0

    def send(self, items: list[dict[str, Any]], sdk: dict[str, Any]) -> list[SendResult]:
        self.sent += len(items)
        return [SendResult(status=202)]

    def stop(self) -> None:
        self.stops += 1


def test_a_close_from_inside_the_sdk_only_asks_the_worker_to_stop() -> None:
    transport = Transport()
    worker = BackgroundWorker(transport, lambda: SDK, SdkLogger())
    assert worker.submit({"type": "event"}, 10)
    work = _logger.Work()
    old = _logger.start_work(work)
    try:
        assert worker.close(5)
    finally:
        _logger.end_work(old)
    assert worker.join(5)
    assert (transport.sent, transport.stops) == (1, 0)


def test_the_report_of_the_unsent_events_holds_its_lock_with_the_mark() -> None:
    worker = BackgroundWorker(Transport(), lambda: SDK, SdkLogger())
    marks: list[bool] = []

    class Lock:
        def __enter__(self) -> None:
            marks.append(_logger.is_busy())

        def __exit__(self, *args: object) -> None:
            pass

    worker._lock = Lock()  # type: ignore[assignment]
    worker.report_unsent()
    assert marks == [True]
    assert not _logger.is_busy()


def test_a_flush_on_the_thread_of_the_worker_does_not_wait_for_itself() -> None:
    results: list[tuple[bool, bool]] = []

    class Nested(Transport):
        def send(self, items: list[dict[str, Any]], sdk: dict[str, Any]) -> list[SendResult]:
            # A real wait puts an item in the queue.
            results.append((worker.flush(0), worker._queue.empty()))
            return super().send(items, sdk)

    worker = BackgroundWorker(Nested(), lambda: SDK, SdkLogger())
    assert worker.submit({"type": "event"}, 10)
    assert worker.flush(10)
    assert results == [(False, True)]
    assert worker.close(5)


def test_a_flush_waits_for_a_thread_that_another_thread_starts_now(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    transport = Transport()
    worker = BackgroundWorker(transport, lambda: SDK, SdkLogger())
    real = threading.Thread.start
    in_start, go_on = threading.Event(), threading.Event()

    def start(self: threading.Thread) -> None:
        if self.name == "mothtrap-worker":
            in_start.set()
            assert go_on.wait(10)
        real(self)

    monkeypatch.setattr(threading.Thread, "start", start)
    first = threading.Thread(target=worker.submit, args=({"type": "event"}, 10))
    first.start()
    assert in_start.wait(10)
    # The lock is free, so this thread does not wait for the start.
    assert worker.submit({"type": "event"}, 10)
    results: list[bool] = []
    second = threading.Thread(target=lambda: results.append(worker.flush(10)))
    second.start()
    go_on.set()
    first.join(10)
    second.join(10)
    assert results == [True]
    assert worker.close(5)
    assert transport.sent == 2


@pytest.mark.skipif(sys.version_info >= (3, 12), reason="The collector is safe there.")
def test_the_sdk_sets_no_context_variable_in_a_collection() -> None:
    inside: list[bool] = []

    class Leaky:
        def __init__(self) -> None:
            self.me = self

        def __del__(self) -> None:
            before = scope._current.get()
            inside.append(_collector.is_collecting())
            mothtrap.set_tag("a", 1)
            inside.append(scope._current.get() is before)
            with mothtrap.isolation_scope():
                inside.append(scope._current.get() is before)

    def collect() -> None:
        Leaky()
        gc.collect()

    contextvars.Context().run(collect)
    assert inside == [True, True, True]
    assert not _collector.is_collecting()


def test_a_child_keeps_only_the_mark_of_the_thread_that_forks() -> None:
    """A new thread of the child can get the id of a thread that is gone."""
    marks: Marks[_logger.Work] = Marks()
    own, other = _logger.Work(), _logger.Work()
    marks.set(own)
    thread = threading.Thread(target=marks.set, args=(other,))
    thread.start()
    thread.join()
    assert len(marks._refs) == 2
    marks.after_fork()
    assert marks.get() is own
    assert len(marks._refs) == 1

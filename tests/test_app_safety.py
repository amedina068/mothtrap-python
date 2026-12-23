"""Tests that the SDK does not change, stop or slow down the app."""

from __future__ import annotations

import contextvars
import logging
import os
import random
import re
import signal
import sys
import threading
import time
from collections.abc import Callable
from pathlib import Path
from types import FrameType
from typing import Any

import pytest

import mothtrap
from mothtrap import scrubber as scrubber_module
from mothtrap import serializer
from mothtrap._logger import SdkLogger
from mothtrap.integrations.logging import MothtrapHandler
from mothtrap.options import build_options
from mothtrap.scrubber import FILTERED, Scrubber
from mothtrap.serializer import MAX_REPR_SECONDS, repr_budget, serialize
from mothtrap.stacktrace import MAX_FRAMES, StacktraceBuilder
from mothtrap.transport import BackgroundWorker, SendState

from .conftest import events, only_event
from .test_integrations import run_script
from .test_transport import SDK, FakeHttp, Recorder, transport

# The app logs. Each script runs in a new process, so pytest adds no handler.

LOG_SDK = "import logging\nmothtrap.init(transport=Print(), logging_event_level=logging.ERROR)\n"


def test_basic_config_after_init_still_works(tmp_path: Path) -> None:
    result = run_script(
        tmp_path,
        LOG_SDK
        + "logging.basicConfig(level=logging.INFO, format='APP %(message)s')\n"
        + "logging.info('hello')\nlogging.error('bad')\n",
    )
    assert "APP hello" in result.stderr
    assert "APP bad" in result.stderr
    assert result.stdout.count("SENT") == 1


def test_an_app_with_no_logging_setup_keeps_its_warnings(tmp_path: Path) -> None:
    result = run_script(tmp_path, LOG_SDK + "logging.getLogger('shop').warning('low stock')\n")
    assert result.stderr.splitlines() == ["low stock"]
    assert "SENT" not in result.stdout


def test_flask_still_prints_its_traceback(tmp_path: Path) -> None:
    pytest.importorskip("flask")
    result = run_script(
        tmp_path,
        LOG_SDK
        + "from flask import Flask\napp = Flask('shop')\n"
        + "@app.get('/')\ndef index():\n    raise RuntimeError('boom')\n"
        + "assert app.test_client().get('/').status_code == 500\n",
    )
    assert result.returncode == 0, result.stderr
    assert "Exception on / [GET]" in result.stderr
    assert "RuntimeError: boom" in result.stderr
    assert result.stdout.count("SENT") == 1


def test_the_sdk_log_line_never_becomes_an_event(tmp_path: Path) -> None:
    result = run_script(
        tmp_path,
        "import logging\n"
        "app = logging.getLogger('shop')\n"
        "client = mothtrap.init(transport=Print(), logger=app.error,\n"
        "    logging_event_level=logging.ERROR)\n"
        "client.logger.error('a problem')\n",
    )
    assert "[mothtrap] a problem" in result.stderr
    assert "SENT" not in result.stdout


@pytest.fixture
def log_sdk(memory: mothtrap.MemoryTransport) -> mothtrap.MemoryTransport:
    init_with_logging(memory)
    return memory


def init_with_logging(memory: mothtrap.MemoryTransport) -> None:
    mothtrap.init(
        transport=memory,
        register_error_handlers=False,
        logging_breadcrumb_level=logging.INFO,
        logging_event_level=logging.ERROR,
    )


def messages(memory: mothtrap.MemoryTransport) -> list[str]:
    return [event["message"]["formatted"] for event in events(memory)]


def test_init_adds_no_handler_to_the_root_logger(log_sdk: mothtrap.MemoryTransport) -> None:
    handlers = logging.getLogger().handlers
    assert not [handler for handler in handlers if isinstance(handler, MothtrapHandler)]
    logging.getLogger("tests.one").error("one")
    assert messages(log_sdk) == ["one"]


def test_a_logger_that_does_not_propagate_stays_out(
    log_sdk: mothtrap.MemoryTransport, monkeypatch: pytest.MonkeyPatch
) -> None:
    private = logging.getLogger("tests.private")
    monkeypatch.setattr(private, "propagate", False)
    monkeypatch.setattr(private, "handlers", [logging.NullHandler()])
    private.error("private")
    logging.getLogger("tests.private.child").error("child")
    assert messages(log_sdk) == []
    # A handler that the app adds by hand still works.
    monkeypatch.setattr(private, "handlers", [MothtrapHandler(event_level=logging.ERROR)])
    private.error("by hand")
    assert messages(log_sdk) == ["by hand"]


def test_a_disabled_logger_and_a_low_level_stay_out(
    log_sdk: mothtrap.MemoryTransport, monkeypatch: pytest.MonkeyPatch
) -> None:
    log = logging.getLogger("tests.level")
    monkeypatch.setattr(log, "disabled", True)
    log.error("disabled")
    monkeypatch.setattr(log, "disabled", False)
    monkeypatch.setattr(log, "level", logging.CRITICAL)
    log._cache.clear()  # type: ignore[attr-defined]
    log.error("below the level")
    log.critical("sent")
    log._cache.clear()  # type: ignore[attr-defined]
    assert messages(log_sdk) == ["sent"]


def test_a_handler_by_hand_gives_no_second_event(
    log_sdk: mothtrap.MemoryTransport, monkeypatch: pytest.MonkeyPatch
) -> None:
    log = logging.getLogger("tests.twice")
    monkeypatch.setattr(log, "handlers", [MothtrapHandler(event_level=logging.WARNING)])
    log.error("one event")
    log.warning("lower level")
    assert messages(log_sdk) == ["one event", "lower level"]


def test_a_second_init_and_a_close_leave_nothing_behind(
    memory: mothtrap.MemoryTransport,
) -> None:
    original = logging.Logger.callHandlers
    for _ in range(3):
        init_with_logging(memory)
    logging.getLogger("tests.again").error("one time")
    assert messages(memory) == ["one time"]
    mothtrap.close()
    assert logging.Logger.callHandlers is original
    logging.getLogger("tests.again").error("after close")
    assert len(memory.events) == 1


def test_other_code_that_wraps_the_function_later_still_works(
    memory: mothtrap.MemoryTransport, monkeypatch: pytest.MonkeyPatch
) -> None:
    seen: list[str] = []
    original = logging.Logger.callHandlers
    init_with_logging(memory)
    inner = logging.Logger.callHandlers

    def other(self: logging.Logger, record: logging.LogRecord) -> None:
        seen.append(record.getMessage())
        inner(self, record)

    monkeypatch.setattr(logging.Logger, "callHandlers", other)
    mothtrap.close()
    init_with_logging(memory)
    logging.getLogger("tests.wrapped").error("one time")
    assert messages(memory) == ["one time"]
    assert seen == ["one time"]
    monkeypatch.undo()
    mothtrap.close()
    assert logging.Logger.callHandlers is original


# The hooks and the exit.


def test_the_traceback_comes_before_the_capture(tmp_path: Path) -> None:
    result = run_script(
        tmp_path,
        "import sys\n"
        "from mothtrap.integrations import excepthook\n"
        "excepthook.uninstall()\n"
        "sys.excepthook = lambda *args: print('TRACEBACK', flush=True)\n"
        "mothtrap.init(transport=Print(), before_send=lambda event, hint:\n"
        "    print('CAPTURE', flush=True) or event)\n"
        "raise RuntimeError('boom')\n",
    )
    assert result.returncode == 1
    lines = result.stdout.splitlines()
    assert [line.split()[0] for line in lines] == ["TRACEBACK", "CAPTURE", "SENT"]


def test_an_uncaught_exception_waits_one_time(tmp_path: Path) -> None:
    result = run_script(
        tmp_path,
        "from mothtrap.transport import BackgroundWorker\n"
        "real = BackgroundWorker.flush\n"
        "def flush(self, timeout):\n"
        "    print('WAIT', timeout, flush=True)\n"
        "    return real(self, timeout)\n"
        "BackgroundWorker.flush = flush\n"
        "raise RuntimeError('boom')\n",
    )
    assert result.stdout.count("WAIT") == 1
    assert "SENT" in result.stdout


class Stuck:
    """A transport that sends nothing until the test ends."""

    def __init__(self) -> None:
        self.gate = threading.Event()
        self.entered = threading.Event()

    def send(self, items: list[dict[str, Any]], sdk: dict[str, Any]) -> list[Any]:
        self.entered.set()
        self.gate.wait(30)
        return []


def test_a_second_init_does_not_wait(monkeypatch: pytest.MonkeyPatch) -> None:
    waits: list[float] = []
    real = BackgroundWorker.flush

    def flush(self: BackgroundWorker, timeout: float) -> bool:
        waits.append(timeout)
        return real(self, timeout)

    monkeypatch.setattr(BackgroundWorker, "flush", flush)
    stuck = Stuck()
    try:
        for _ in range(3):
            mothtrap.init(transport=stuck, register_error_handlers=False)
            mothtrap.capture_message("one")
        assert waits == [0.0, 0.0]
    finally:
        stuck.gate.set()


def test_all_the_clients_share_one_exit_wait(monkeypatch: pytest.MonkeyPatch) -> None:
    from mothtrap import api

    stuck = Stuck()
    try:
        for _ in range(6):
            mothtrap.init(transport=stuck, register_error_handlers=False, shutdown_timeout=0.3)
            mothtrap.capture_message("one")
        started = time.monotonic()
        api._shutdown()
        # Six waits of 0.3 seconds are 1.8 seconds.
        assert time.monotonic() - started < 1.5
    finally:
        stuck.gate.set()


@pytest.mark.skipif(not hasattr(os, "fork"), reason="needs os.fork")
@pytest.mark.filterwarnings("ignore::DeprecationWarning")
def test_a_fork_with_a_held_lock_does_not_hang() -> None:
    from mothtrap import api

    client = mothtrap.init(
        url="http://127.0.0.1:9", key="mts_" + "0" * 32, register_error_handlers=False
    )
    worker, state = client._worker, client.state
    assert worker is not None
    assert state is not None
    # Another thread holds the locks at the moment of the fork.
    locks = [state._lock, worker._lock, client.logger._lock, api._lock]
    for lock in locks:
        lock.acquire()
    pid = os.fork()
    if pid == 0:
        try:
            client.logger.error("in the child")
            code = 0 if mothtrap.capture_message("in the child") else 3
            mothtrap.close(0)
        except BaseException:
            code = 4
        os._exit(code)
    for lock in locks:
        lock.release()
    limit = time.monotonic() + 20
    while time.monotonic() < limit:
        found, status = os.waitpid(pid, os.WNOHANG)
        if found:
            assert os.waitstatus_to_exitcode(status) == 0
            return
        time.sleep(0.02)
    os.kill(pid, signal.SIGKILL)
    os.waitpid(pid, 0)
    pytest.fail("The child did not end.")


# The cost of a capture.


def recurse(depth: int) -> None:
    if depth == 0:
        raise ValueError("deep")
    recurse(depth - 1)


def test_the_sdk_builds_only_the_frames_that_it_keeps(
    sdk: mothtrap.MemoryTransport, monkeypatch: pytest.MonkeyPatch
) -> None:
    built: list[int] = []
    real = StacktraceBuilder.frame

    def frame(self: StacktraceBuilder, found: FrameType, lineno: int) -> dict[str, Any]:
        built.append(lineno)
        return real(self, found, lineno)

    monkeypatch.setattr(StacktraceBuilder, "frame", frame)
    with pytest.raises(ValueError) as caught:
        recurse(600)
    mothtrap.capture_exception(caught.value)
    frames = only_event(sdk)["exceptions"][0]["frames"]
    assert len(frames) == len(built) == MAX_FRAMES
    assert frames[0]["function"] == "recurse"
    assert frames[-1]["function"] == "test_the_sdk_builds_only_the_frames_that_it_keeps"


def test_the_sample_rate_applies_before_the_build(memory: mothtrap.MemoryTransport) -> None:
    calls: list[object] = []
    client = mothtrap.Client(build_options(transport=memory, sample_rate=0.0))
    client.events.from_message = lambda *args: calls.append(args)  # type: ignore[assignment]
    assert client.capture_message("one") is None
    assert calls == []


def test_the_repr_calls_of_one_event_share_a_budget(monkeypatch: pytest.MonkeyPatch) -> None:
    now = [0.0]

    class Clock:
        @staticmethod
        def monotonic() -> float:
            return now[0]

    monkeypatch.setattr(serializer, "time", Clock)
    calls: list[int] = []

    class Slow:
        def __repr__(self) -> str:
            calls.append(1)
            now[0] += MAX_REPR_SECONDS
            return "slow"

    with repr_budget():
        assert serialize([Slow() for _ in range(20)]) == ["slow"] + ["[Truncated]"] * 19
        assert serialize(Slow()) == "[Truncated]"
        # A plain value needs no code of the app.
        assert serialize({"a": [1, "b", None]}) == {"a": [1, "b", None]}
    assert len(calls) == 1
    with repr_budget():
        assert serialize(Slow()) == "slow"


# The SDK never throws.


class BadText(Exception):
    def __str__(self) -> str:
        raise ValueError("no text")

    __repr__ = __str__


class Exits:
    def __repr__(self) -> str:
        raise SystemExit(3)


def test_odd_objects_do_not_throw(memory: mothtrap.MemoryTransport) -> None:
    def fails(event: Any, hint: Any) -> Any:
        raise BadText

    lines: list[str] = []
    mothtrap.init(
        transport=memory,
        before_send=fails,
        logger=lines.append,
        register_error_handlers=False,
        logging_breadcrumb_level=None,
    )
    mothtrap.set_extra("exits", Exits())
    assert mothtrap.capture_message(BadText()) is not None  # type: ignore[arg-type]
    assert mothtrap.capture_exception(BadText()) is not None
    assert events(memory)[0]["extra"]["exits"] == "[tests.test_app_safety.Exits]"
    assert lines == ["[mothtrap] before_send failed: BadText"]


def test_a_capture_near_the_recursion_limit_does_not_throw(
    sdk: mothtrap.MemoryTransport,
) -> None:
    def at_depth(depth: int, call: Callable[[], object]) -> None:
        if depth > 0:
            at_depth(depth - 1, call)
            return
        call()

    def capture() -> None:
        mothtrap.capture_message("deep")
        mothtrap.capture_exception(ValueError("deep"))
        mothtrap.add_breadcrumb("deep")
        mothtrap.set_tag("a", "b")

    def nothing() -> None:
        pass

    problems: list[BaseException] = []

    def run() -> None:
        # The deepest call that the test itself can make. Some versions of Python
        # also count the C functions, so the test measures it.
        deepest = sys.getrecursionlimit()
        while True:
            try:
                at_depth(deepest, nothing)
                break
            except RecursionError:
                deepest -= 1
        try:
            # Fewer than 4 free levels are not sufficient for the call itself.
            for free in range(4, 60):
                at_depth(deepest - free, capture)
        except BaseException as problem:
            problems.append(problem)

    # A thread, because Python 3.14.4 with coverage keeps a RecursionError as the
    # current exception of the thread, also in a program with no SDK.
    thread = threading.Thread(target=run)
    thread.start()
    thread.join()
    assert problems == []


def test_a_context_from_inside_a_capture_is_not_silent_forever(
    memory: mothtrap.MemoryTransport,
) -> None:
    """A task or a timer that ``before_send`` starts gets a copy of the context.

    The mark "the SDK works now" is in this copy. The same occurs when an
    exception, for example a RecursionError, stops the code that removes the
    mark. The mark must end with the capture, not only with its removal.
    """
    copies: list[contextvars.Context] = []
    inside: list[str | None] = []

    def before_send(event: Any, hint: Any) -> Any:
        if not copies:
            copies.append(contextvars.copy_context())
            inside.append(mothtrap.capture_message("inside the capture"))
            inside.append(copies[0].run(mothtrap.capture_message, "inside the copy"))
        return event

    mothtrap.init(transport=memory, before_send=before_send, register_error_handlers=False)
    mothtrap.capture_message("first")
    assert inside == [None, None]
    assert copies[0].run(mothtrap.capture_message, "later") is not None
    assert messages(memory) == ["first", "later"]


def test_a_used_repr_budget_ends_with_its_event() -> None:
    copies: list[contextvars.Context] = []

    class Slow:
        def __repr__(self) -> str:
            return "slow"

    with repr_budget():
        copies.append(contextvars.copy_context())
        used = copies[0].run(serializer._budget)
        used.seconds = MAX_REPR_SECONDS
        assert copies[0].run(serialize, Slow()) == "[Truncated]"
    del used
    assert copies[0].run(serialize, Slow()) == "slow"


# The scrubber. The reference is the set of rules of v0.1.0.

OLD_URL = re.compile(r"\b([a-z][a-z0-9+.\-]*://[^\s/:@]*):[^\s/@]+@", re.IGNORECASE)
OLD_TOKEN = re.compile(r"\beyJ[A-Za-z0-9_\-]+\.eyJ[A-Za-z0-9_\-]+\.[A-Za-z0-9_\-]*")
OLD_EMAIL = re.compile(r"[A-Za-z0-9._%+\-]+@[A-Za-z0-9\-]+(?:\.[A-Za-z0-9\-]+)*\.[A-Za-z]{2,}")
PARTS = [
    *"aZ9.-_+%@@ \n:/='\"\\é,[]$<>K5",
    *("://", "http", "postgres://", "u:p@", "eyJ", ".eyJ", "eyJa.eyJb.c", "com", ".co"),
    *("x@y.io", "bearer ", "token=", "4111 1111 1111 1111", "mts_" + "0" * 32),
    # Letters that re.IGNORECASE matches with [a-z].
    *("\u0130", "\u0131", "\u017f", "\u212a"),
]


def test_the_linear_rules_hide_the_same_text() -> None:
    source = random.Random(7)
    hidden = 0
    for _ in range(20_000):
        text = "".join(source.choice(PARTS) for _ in range(source.randint(1, 28)))
        url = OLD_URL.sub(rf"\1:{FILTERED}@", text)
        assert scrubber_module._filter_url_passwords(text) == url, text
        assert scrubber_module._filter_web_tokens(text) == OLD_TOKEN.sub(FILTERED, text), text
        assert scrubber_module._filter_emails(text) == OLD_EMAIL.sub(FILTERED, text), text
        hidden += Scrubber().scrub_text(text) != text
    assert hidden > 10_000


@pytest.mark.parametrize("unit", ["a", "a.", "0f", "-eyJ", "a-", "eyJa.", "a@", "a://", "a://b:"])
def test_a_long_run_of_characters_is_not_slow(unit: str) -> None:
    # The rules of v0.1.0 took a time that grew with the square of the length. The
    # start of the text has the characters that turn on all the rules.
    text = ("payload@=:$ " + unit * 524_288)[:524_288]
    started = time.thread_time()
    Scrubber().scrub_text(text)
    assert time.thread_time() - started < 10


def test_deep_json_in_a_body_does_not_throw() -> None:
    assert Scrubber().scrub_body("[" * 100_000) is not None


def test_the_state_counts_a_full_queue() -> None:
    state = SendState()
    sender = transport(FakeHttp(), Recorder())
    worker = BackgroundWorker(
        sender, lambda: SDK, SdkLogger(lambda line: None), max_queue_size=1, state=state
    )
    worker._pending = 1
    assert not worker.submit({"type": "event", "id": "1", "data": {}}, 1)
    assert state.dropped == {"event": 1}

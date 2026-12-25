"""Tests that the SDK does not change, stop or slow down the app."""

from __future__ import annotations

import contextlib
import contextvars
import gc
import inspect
import logging
import os
import random
import re
import signal
import subprocess
import sys
import threading
import time
import uuid
import weakref
from collections.abc import Callable, Iterator, Mapping
from pathlib import Path
from types import FrameType, SimpleNamespace
from typing import Any, ClassVar

import pytest

import mothtrap
from mothtrap import _logger, serializer
from mothtrap import scrubber as scrubber_module
from mothtrap._logger import SdkLogger
from mothtrap.integrations.logging import MothtrapHandler
from mothtrap.integrations.wsgi import MothtrapWSGIMiddleware
from mothtrap.options import build_options
from mothtrap.scrubber import FILTERED, Scrubber
from mothtrap.serializer import MAX_REPR_SECONDS, repr_budget, serialize
from mothtrap.stacktrace import MAX_FRAMES, StacktraceBuilder
from mothtrap.transport import BackgroundWorker, SendState

from .conftest import SERVER_KEY, events, only_event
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


def test_the_capture_comes_before_the_hook_of_the_app(tmp_path: Path) -> None:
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
    assert [line.split()[0] for line in lines] == ["CAPTURE", "TRACEBACK", "SENT"]


LOGGING_HOOKS = (
    "import logging, sys, threading\n"
    "from mothtrap.integrations import excepthook\n"
    "excepthook.uninstall()\n"
    "log = logging.getLogger('shop')\n"
    "sys.excepthook = lambda *args: log.error('crash', exc_info=args)\n"
    "threading.excepthook = lambda args: log.error('crash', exc_info=args[:3])\n"
    "mothtrap.init(transport=Print(), logging_event_level=logging.ERROR)\n"
)


@pytest.mark.parametrize(
    ("body", "mechanism"),
    [
        ("raise RuntimeError('boom')\n", "excepthook"),
        ("t = threading.Thread(target=lambda: 1 / 0)\nt.start()\nt.join()\n", "threading"),
    ],
)
def test_a_hook_that_logs_the_crash_does_not_make_it_handled(
    tmp_path: Path, body: str, mechanism: str
) -> None:
    result = run_script(tmp_path, LOGGING_HOOKS + body)
    assert result.stdout.splitlines() == [f"SENT {{'type': '{mechanism}', 'handled': False}}"]
    assert result.stderr.count("Traceback") == 1


def test_a_hook_that_ends_the_process_can_flush_the_crash(tmp_path: Path) -> None:
    result = run_script(
        tmp_path,
        "import os, sys\n"
        "from mothtrap.integrations import excepthook\n"
        "excepthook.uninstall()\n"
        "sys.excepthook = lambda *args: (mothtrap.flush(), sys.stdout.flush(), os._exit(3))\n"
        "mothtrap.init(transport=Print())\n"
        "raise RuntimeError('boom')\n",
    )
    assert result.returncode == 3
    assert "SENT {'type': 'excepthook', 'handled': False}" in result.stdout


def test_a_before_send_that_exits_does_not_hide_the_traceback(tmp_path: Path) -> None:
    result = run_script(
        tmp_path,
        "import sys\n"
        "mothtrap.init(transport=Print(), before_send=lambda event, hint: sys.exit(4))\n"
        "raise RuntimeError('boom')\n",
    )
    assert "RuntimeError: boom" in result.stderr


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


# The logging integration.


class Intercept(logging.Handler):
    """The ``InterceptHandler`` of the documentation of loguru."""

    def __init__(self) -> None:
        super().__init__()
        self.sources: list[str] = []
        self.callers: list[str] = []

    def emit(self, record: logging.LogRecord) -> None:
        frame, depth = inspect.currentframe(), 0
        while frame and (depth == 0 or frame.f_code.co_filename == logging.__file__):
            frame = frame.f_back
            depth += 1
        assert frame is not None
        self.sources.append(f"{frame.f_globals['__name__']}:{frame.f_code.co_name}")
        self.callers.append(logging.getLogger("shop").findCaller()[2])


def test_the_wrapper_is_not_the_source_of_a_log_line(log_sdk: mothtrap.MemoryTransport) -> None:
    handler = Intercept()
    logger = logging.getLogger("shop")
    logger.addHandler(handler)
    try:
        logger.error("low stock")
    finally:
        logger.removeHandler(handler)
    name = "test_the_wrapper_is_not_the_source_of_a_log_line"
    assert handler.sources == [f"{__name__}:{name}"]
    # Python 3.10 skips three frames first, so it finds the function of the app.
    assert handler.callers == ["emit" if sys.version_info >= (3, 11) else name]


def test_the_stack_of_a_log_event_has_no_frame_of_the_sdk(
    memory: mothtrap.MemoryTransport,
) -> None:
    mothtrap.init(
        transport=memory,
        register_error_handlers=False,
        logging_event_level=logging.ERROR,
        attach_stacktrace=True,
    )
    logging.getLogger("shop").error("low stock")
    frames = only_event(memory)["stacktrace"]["frames"]
    assert not [frame for frame in frames if "_wrapper" in str(frame.get("function"))]


def test_a_logger_that_never_reaches_the_root_stays_out(
    log_sdk: mothtrap.MemoryTransport,
) -> None:
    alone = logging.Logger("audit")
    alone.addHandler(logging.NullHandler())
    alone.error("private")
    logging.getLogger("shop").error("public")
    logging.error("root")
    assert messages(log_sdk) == ["public", "root"]


class Counted:
    """Counts the calls that turn it into text."""

    calls = 0

    def __str__(self) -> str:
        Counted.calls += 1
        return "counted"

    __repr__ = __str__


@pytest.mark.parametrize("with_error", [False, True])
def test_a_log_call_in_a_pause_formats_nothing(with_error: bool) -> None:
    client = mothtrap.init(
        "http://127.0.0.1:9",
        SERVER_KEY,
        logger=lambda line: None,
        register_error_handlers=False,
        logging_breadcrumb_level=None,
        logging_event_level=logging.ERROR,
    )
    assert client.state is not None
    client.state.pause(60)
    # The handler gets the records directly, because pytest formats each record.
    handler = MothtrapHandler()
    Counted.calls = 0
    error = RuntimeError("boom") if with_error else None
    info = (type(error), error, None) if error is not None else None
    handler.handle(logging.LogRecord("shop", logging.ERROR, "", 1, "%s", (Counted(),), info))
    handler.handle(logging.LogRecord("shop", logging.ERROR, "", 1, Counted(), None, info))
    assert Counted.calls == 0
    assert client.state.dropped == {"event": 1 if with_error else 2}


def test_a_log_event_shares_the_repr_budget(
    sdk: mothtrap.MemoryTransport, monkeypatch: pytest.MonkeyPatch
) -> None:
    now = [0.0]
    monkeypatch.setattr(serializer, "time", SimpleNamespace(monotonic=lambda: now[0]))

    class Slow:
        def __repr__(self) -> str:
            now[0] += 1
            return "slow"

    args = (Slow(), Slow())
    MothtrapHandler().handle(logging.LogRecord("shop", logging.ERROR, "", 1, "%r %r", args, None))
    message = only_event(sdk)["message"]
    # Python formats the record in one call. Then no time is left for the params.
    assert message["formatted"] == "slow slow"
    assert message["params"] == ["[Truncated]", "[Truncated]"]
    assert now == [2.0]


def test_a_thread_never_waits_for_the_handler(memory: mothtrap.MemoryTransport) -> None:
    """A second thread logs while the first one is inside ``before_send``."""
    inside = threading.Event()
    done = threading.Event()

    def before_send(event: Any, hint: Any) -> Any:
        if event["message"]["formatted"] == "first":
            inside.set()
            assert done.wait(30)
        return event

    mothtrap.init(
        transport=memory,
        register_error_handlers=False,
        logging_breadcrumb_level=None,
        before_send=before_send,
    )
    handler = MothtrapHandler()

    def handle(text: str) -> None:
        handler.handle(logging.LogRecord("shop", logging.ERROR, __file__, 1, text, None, None))

    first = threading.Thread(target=handle, args=("first",))
    second = threading.Thread(target=handle, args=("second",))
    first.start()
    assert inside.wait(30)
    second.start()
    second.join(10)
    waited = second.is_alive()
    done.set()
    first.join(30)
    second.join(30)
    assert not waited
    assert sorted(messages(memory)) == ["first", "second"]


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
    locks: list[Any] = [state._lock, worker._lock, worker._report_lock, api._lock]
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
    lines: list[str] = []

    def fails(event: Any, hint: Any) -> Any:
        if not lines:
            raise BadText
        return event

    mothtrap.init(
        transport=memory,
        before_send=fails,
        logger=lines.append,
        register_error_handlers=False,
        logging_breadcrumb_level=None,
    )
    mothtrap.set_extra("exits", Exits())
    assert mothtrap.capture_exception(BadText()) is None
    assert lines == ["[mothtrap] before_send raised BadText. The SDK dropped the event."]
    assert mothtrap.capture_message(BadText()) is not None  # type: ignore[arg-type]
    assert mothtrap.capture_exception(BadText()) is not None
    assert events(memory)[0]["extra"]["exits"] == "[tests.test_app_safety.Exits]"
    assert len(lines) == 1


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
    """The mark "the SDK works now" belongs to the thread, not to the context.

    A task or a timer that ``before_send`` starts gets a copy of the context. A
    capture in this copy is silent only while the first capture works.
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


def test_a_mark_that_the_sdk_did_not_remove_ends_with_its_capture(
    sdk: mothtrap.MemoryTransport,
) -> None:
    """An exception, for example a RecursionError, can stop the code that removes the mark."""
    work = _logger.Work()
    old = _logger.start_work(work)
    try:
        assert mothtrap.capture_message("inside") is None
        del work
        assert mothtrap.capture_message("later") is not None
    finally:
        _logger.end_work(old)
    assert messages(sdk) == ["later"]


def test_a_used_repr_budget_ends_with_its_event() -> None:
    class Slow:
        def __repr__(self) -> str:
            return "slow"

    with repr_budget():
        used = serializer._budget()
        used.seconds = MAX_REPR_SECONDS
        assert serialize(Slow()) == "[Truncated]"
        mark = weakref.ref(used)
    # The code that removes the budget did not run.
    serializer._active.restore(mark)
    del used
    assert serialize(Slow()) == "slow"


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
        emails = scrubber_module._filter_emails(text).replace(scrubber_module._WAS_EMAIL, "")
        assert emails == OLD_EMAIL.sub(FILTERED, text), text
        hidden += Scrubber().scrub_text(text) != text
    assert hidden > 10_000


@pytest.mark.parametrize(
    "unit",
    [
        "a",
        "a.",
        "0f",
        "-eyJ",
        "a-",
        "eyJa.",
        "a@",
        "a://",
        "a://b:",
        "sk-",
        "ghp_",
        "xoxb-",
        "sk-ant-",
    ],
)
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


class SlowText:
    def __str__(self) -> str:
        return "card"

    __repr__ = __str__


class NoText:
    def __str__(self) -> str:
        raise RuntimeError("no text")


def test_a_key_with_no_name_does_not_send_its_value(
    sdk: mothtrap.MemoryTransport, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The budget is over from the start. The names of the simple keys stay known."""
    monkeypatch.setattr(serializer, "MAX_REPR_SECONDS", 0.0)
    values: Any = {
        b"password": "secret-1",
        ("password", 1): "secret-2",
        SlowText(): "secret-3",
        NoText(): "secret-4",
        b"order": "A-1",
        7: "seven",
        None: "none",
        2.5: "float",
        True: "true",
    }
    mothtrap.set_extra("values", values)
    mothtrap.set_context("values", values)
    mothtrap.add_breadcrumb("values", data={"values": values})
    mothtrap.capture_message("Values {values}", params={"values": 1})
    event = only_event(sdk)
    assert "secret-" not in str(event)
    assert event["extra"]["values"] == {
        "b'password'": FILTERED,
        "[Truncated]": "[Truncated]",
        "b'order'": "A-1",
        "7": "seven",
        "None": "none",
        "2.5": "float",
        "True": "true",
    }


def test_a_key_that_fails_to_become_text_does_not_send_its_value() -> None:
    assert serialize({NoText(): "secret", "a": 1}) == {"[Truncated]": "[Truncated]", "a": 1}


@pytest.mark.parametrize(
    "key", [b"password", b"api_key", b"pin", b"code", ("token", 2), 5, None, uuid.UUID(int=5)]
)
def test_the_name_of_a_key_stays_the_same(key: Any) -> None:
    """The scrubber sees the text that it saw in v0.1.0."""
    assert list(serialize({key: 1})) == [str(key)]


class ClassFails:
    @property
    def __class__(self) -> Any:
        raise RuntimeError("no class")

    @__class__.setter
    def __class__(self, value: Any) -> None:
        pass


@pytest.mark.parametrize("make", [lambda: 10**5000, ClassFails])
def test_one_bad_value_does_not_remove_the_event(
    memory: mothtrap.MemoryTransport, make: Callable[[], Any]
) -> None:
    value = make()
    mothtrap.init(transport=memory, include_frame_vars=True, register_error_handlers=False)
    mothtrap.set_extra("order", {"bad": value, "good": 1})
    try:
        raise ValueError("one")
    except ValueError as error:
        mothtrap.capture_exception(error)
    event = only_event(memory)
    assert event["extra"]["order"]["good"] == 1
    assert str(event["extra"]["order"]["bad"]).startswith("[")


class SlowMapping(Mapping[str, int]):
    def __len__(self) -> int:
        return 100

    def __iter__(self) -> Iterator[str]:
        return (str(number) for number in range(100))

    def __getitem__(self, key: str) -> int:
        time.sleep(0.02)
        return 1


def test_a_slow_mapping_shares_the_repr_budget() -> None:
    started = time.monotonic()
    with repr_budget():
        out = serialize({"slow": SlowMapping(), "good": 1})
    assert time.monotonic() - started < MAX_REPR_SECONDS + 0.5
    assert out["slow"]["0"] == 1
    assert out["slow"]["..."] == serializer.TRUNCATED
    assert out["good"] == 1


def test_a_log_event_has_the_frame_of_its_log_call(log_sdk: mothtrap.MemoryTransport) -> None:
    def helper() -> None:
        logging.getLogger("tests.place").error("one", stacklevel=2)

    def caller() -> None:
        helper()
        logging.getLogger("tests.place").error("two", stack_info=True)

    caller()
    one, two = events(log_sdk)
    [frame] = one["stacktrace"]["frames"]
    assert frame["function"].endswith("caller")
    assert frame["file"] == "tests/test_app_safety.py"
    assert two["stacktrace"]["frames"][0]["function"].endswith("caller")
    assert len(two["stacktrace"]["frames"]) > 1


def test_a_log_event_from_another_thread_has_no_frame(log_sdk: mothtrap.MemoryTransport) -> None:
    record = logging.LogRecord("tests.queue", logging.ERROR, "/app/other.py", 5, "one", (), None)
    logging.getLogger("tests.queue").handle(record)
    assert "stacktrace" not in only_event(log_sdk)


@pytest.mark.parametrize("level", [None, logging.ERROR])
def test_a_log_line_about_a_full_stack_stops_nothing(level: int | None) -> None:
    script = f"""
import logging, sys
import mothtrap

mothtrap.init(
    transport=mothtrap.MemoryTransport(),
    logging_event_level={level},
    ignore_messages=["never"],
    include_frame_vars=True,
)
logging.basicConfig(level=logging.INFO, stream=open(sys.argv[1], "w"))
logging.raiseExceptions = False
raised = 0

def deep(number):
    global raised
    try:
        return deep(number + 1)
    except RecursionError:
        logging.exception("deep %s", number, extra={{"found": {{"a": [1]}}}})
        raised += 1
        if raised % 7 == 0:
            return number
        raise

for limit in range(300, 700, 45):
    sys.setrecursionlimit(limit)
    raised = 0
    deep(0)
sys.setrecursionlimit(1000)
logging.info("after")
assert mothtrap.get_current_scope().breadcrumbs[-1]["message"] == "after"
"""
    command = [sys.executable, "-c", script, os.devnull]
    result = subprocess.run(command, capture_output=True, text=True, timeout=100, check=False)
    assert result.returncode == 0, result.stderr[-2000:]


class Local:
    """An object that a weak reference can follow."""

    seen: ClassVar[list[weakref.ref[Local]]] = []

    def fail(self) -> None:
        local = Local()
        Local.seen.append(weakref.ref(local))
        raise ValueError("x")


@pytest.fixture
def no_collector() -> Iterator[None]:
    Local.seen.clear()
    # The SDK does not change a frame that has a trace function, and the coverage tool has one.
    trace = sys.gettrace()
    sys.settrace(None)
    gc.collect()
    gc.disable()
    yield
    gc.enable()
    sys.settrace(trace)


def is_gone() -> bool:
    assert mothtrap.flush()
    return bool(Local.seen) and all(ref() is None for ref in Local.seen)


@pytest.mark.usefixtures("no_collector")
@pytest.mark.parametrize("include_frame_vars", [False, True])
def test_a_captured_exception_does_not_stay_in_memory(include_frame_vars: bool) -> None:
    memory = mothtrap.MemoryTransport()
    mothtrap.init(transport=memory, include_frame_vars=include_frame_vars)

    class App:
        """Python 3.10 reads "self" for the name of the function."""

        def chained(self) -> None:
            try:
                try:
                    Local().fail()
                except ValueError as inner:
                    raise KeyError("y") from inner
            except KeyError as error:
                mothtrap.capture_exception(error)

        def __call__(self, environ: Any, start_response: Any) -> list[bytes]:
            Local().fail()
            return []

    App().chained()
    # Not pytest.raises(), because it keeps the exception.
    with contextlib.suppress(ValueError):
        list(MothtrapWSGIMiddleware(App())({"PATH_INFO": "/"}, lambda *_: None))
    assert len(Local.seen) == 2
    assert is_gone()
    assert len(memory.events) == 2


def test_the_sdk_keeps_the_dict_that_locals_gave_to_the_app(
    sdk: mothtrap.MemoryTransport,
) -> None:
    mothtrap.init(transport=sdk, include_frame_vars=True)
    value = 7
    mine = locals()
    try:
        raise ValueError("x")
    except ValueError as error:
        mothtrap.capture_exception(error)
    assert mine["value"] == value
    assert sdk is mine["sdk"]


# Before Python 3.13, these names are only in the dict of "f_locals".
RUNNING_FRAMES = '''
import asyncio, contextlib, sys, threading
import mothtrap

out = {}
memory = mothtrap.MemoryTransport()
if "sdk" in sys.argv:
    mothtrap.init(transport=memory, include_frame_vars="vars" in sys.argv)

def capture():
    """Captures an exception of the function that calls this function."""
    mothtrap.capture_exception(sys.exc_info()[1])

def value(name, names):
    return names.get(name, "is not there")

def function(first, *rest, **named):
    later = None
    exec("x = 41; first = 5")
    locals()["y"] = 7
    try:
        1 / 0
    except ZeroDivisionError:
        capture()
    exec("z = locals().get('x', 0) + 1")
    later = 3
    mine = {name: item for name, item in locals().items() if name != "mine"}
    return value("x", locals()), value("z", locals()), eval("first"), sorted(mine.items(), key=str)

class App:
    def method(self):
        exec("x = 41")
        locals()["y"] = 7
        for _ in range(2):
            try:
                1 / 0
            except ZeroDivisionError:
                capture()
        names = sorted(locals())
        return value("x", locals()), value("y", locals()), type(eval("self")).__name__, names

def generator():
    exec("x = 1")
    for number in range(3):
        try:
            1 / 0
        except ZeroDivisionError:
            capture()
        yield value("x", locals()), value("number", locals()), sorted(locals())
        exec("x = locals().get('x', 0) + 1")

async def coroutine():
    exec("x = 1")
    for number in range(3):
        try:
            await asyncio.sleep(0)
            1 / 0
        except ZeroDivisionError:
            capture()
        await asyncio.sleep(0)
        exec("x = locals().get('x', 0) + 1")
    return value("x", locals()), eval("number"), sorted(locals())

async def two_coroutines():
    return await asyncio.gather(coroutine(), coroutine())

def comprehension():
    exec("x = 41")
    def fail(number):
        try:
            1 / 0
        except ZeroDivisionError:
            capture()
        return number
    def broken():
        try:
            return [1 / number for number in (1, 0)]
        except ZeroDivisionError:
            capture()
        return sorted(locals())
    found = [fail(number) + eval("number") for number in range(3)]
    return found, value("x", locals()), broken(), [sorted(locals()) for _ in range(2)][1:]

def nested():
    cell = 1
    exec("x = 41")
    def inner():
        nonlocal cell
        exec("w = 5")
        cell += 1
        try:
            1 / 0
        except ZeroDivisionError:
            capture()
        cell += 1
        return value("w", locals()), eval("cell"), sorted(locals().items())
    found = inner()
    try:
        inner()
        1 / 0
    except ZeroDivisionError:
        capture()
    return found, value("x", locals()), eval("cell"), cell, value("cell", locals())

def held():
    mine = locals()
    mine["x"] = 41
    kept = 1
    locals()
    try:
        1 / 0
    except ZeroDivisionError:
        capture()
    return mine["x"], value("kept", mine), sorted(mine)

def during_exec():
    kept = 1
    exec("x = 41\\ntry:\\n    1 / 0\\nexcept ZeroDivisionError:\\n    capture()\\ny = x + kept")
    return value("y", locals()), sorted(locals())

def other_thread():
    exec("x = 41")
    kept = 1
    go, done, sent = threading.Event(), threading.Event(), []
    def capture_it():
        go.wait(10)
        for _ in range(100):
            mothtrap.capture_exception(ValueError().with_traceback(sent[0].__traceback__))
        done.set()
    thread = threading.Thread(target=capture_it)
    thread.start()
    try:
        1 / 0
    except ZeroDivisionError as error:
        sent.append(error)
    go.set()
    wrong = turns = 0
    # Python 3.13 and later do not keep "x".
    missing = 41 if sys.version_info >= (3, 13) else None
    while turns < 200 or not done.is_set():
        turns += 1
        names = locals()
        wrong += names.get("kept") != 1 or names.get("x", missing) != 41
        del names
    thread.join()
    sent.clear()
    return wrong, value("x", locals()), kept

class Manager:
    def __enter__(self):
        exec("x = 41")
        return self
    def __exit__(self, *error):
        exec("x = 41")
        mothtrap.capture_exception(error[1])
        self.found = value("x", locals()), len(locals())
        return True

def manager():
    exec("x = 41")
    with Manager() as one:
        1 / 0
    return one.found, value("x", locals()), sorted(locals())

def traced(set_function):
    """A trace function writes the dict back to the variables of the frame."""
    seen = []
    def trace(frame, event, argument):
        if frame.f_code is run.__code__ and errors and not seen:
            seen.append(event)
            mothtrap.capture_exception(errors[0])
        return trace
    errors = []
    def run():
        first = 1
        try:
            1 / 0
        except ZeroDivisionError as error:
            errors.append(error)
        len("the profile function runs here")
        second = 2
        return first, second
    set_function(trace)
    try:
        return run()
    finally:
        set_function(None)
        errors.clear()

out["function"] = function(1, 2, a=3)
out["method"] = App().method()
out["generator"] = list(generator())
out["coroutine"] = asyncio.run(two_coroutines())
out["comprehension"] = comprehension()
out["nested"] = nested()
out["held"] = held()
out["during exec"] = during_exec()
out["other thread"] = other_thread()
out["manager"] = manager()
out["trace"] = traced(sys.settrace)
out["profile"] = traced(sys.setprofile)
for name, result in out.items():
    print(name, result)
if "sdk" in sys.argv:
    assert mothtrap.flush(20)
    assert len(memory.events) > 100, len(memory.events)
'''


@pytest.mark.parametrize("arguments", [["sdk"], ["sdk", "vars"]])
def test_a_capture_does_not_change_the_variables_of_a_running_function(
    arguments: list[str], tmp_path: Path
) -> None:
    script = tmp_path / "app.py"
    script.write_text(RUNNING_FRAMES)

    def run(*names: str) -> list[str]:
        command = [sys.executable, str(script), *names]
        result = subprocess.run(command, capture_output=True, text=True, timeout=60, check=False)
        assert result.returncode == 0, result.stderr[-2000:]
        return result.stdout.splitlines()

    assert run(*arguments) == run()

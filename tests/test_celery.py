"""Tests of the Celery integration: the signals in this process, then real workers."""

from __future__ import annotations

import ast
import contextlib
import json
import logging
import os
import signal
import subprocess
import sys
import time
from collections import Counter
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest
from billiard.exceptions import SoftTimeLimitExceeded, TimeLimitExceeded, WorkerLostError
from celery import Celery, signals
from celery.app.trace import build_tracer
from celery.exceptions import Ignore, Reject, Retry
from celery.utils.log import get_task_logger

import mothtrap
from mothtrap._outage import SharedOutage
from mothtrap.integrations import celery as integration
from mothtrap.scope import get_current_scope

from .conftest import ROOT, SERVER_KEY, events, only_event
from .test_processes import mothtrap_server


@pytest.fixture(autouse=True)
def clean_integration(clean_state: None, monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    for name, value in {"_base": None, "_has_run": False, "_explicit": False}.items():
        monkeypatch.setattr(integration, name, value)
    integration._timeouts.clear()
    yield
    integration._run.set(None)


@pytest.fixture
def app() -> Celery:
    app = Celery("tests", broker="memory://", set_as_current=False)
    app.conf.task_ignore_result = True
    return app


@pytest.fixture
def celery(memory: mothtrap.MemoryTransport) -> Iterator[mothtrap.MemoryTransport]:
    mothtrap.init(transport=memory, logging_event_level=logging.ERROR)
    yield memory
    mothtrap.init(transport=memory, register_error_handlers=False)


def run(app: Celery, task: Any, task_id: str = "t-1", *args: Any, **request: Any) -> None:
    """Runs a task as a worker does it."""
    app.finalize()
    info = {"id": task_id, "is_eager": False, "delivery_info": {"routing_key": "mail"}, **request}
    build_tracer(task.name, task, app=app)(task_id, args, {}, info)


class Expected(Exception):
    pass


# One task


def test_a_failed_task_makes_one_event(celery: mothtrap.MemoryTransport, app: Celery) -> None:
    @app.task(name="mail.send", max_retries=3, shared=False)
    def send(address: str) -> None:
        raise ValueError("no")

    private = "-".join(["private", "value"])
    run(app, send, "t-1", private, retries=1)
    event = only_event(celery)
    assert event["transaction"] == "mail.send"
    assert event["tags"] == {"celery_task_id": "t-1"}
    assert event["contexts"]["job"] == {
        "name": "mail.send",
        "id": "t-1",
        "queue": "mail",
        "attempts": 2,
        "max_tries": 4,
    }
    assert event["exceptions"][0]["mechanism"] == {"type": "celery", "handled": False}
    assert "fingerprint" not in event
    assert private not in json.dumps(event)


def test_a_normal_end_of_a_task_makes_no_event(
    celery: mothtrap.MemoryTransport, app: Celery
) -> None:
    @app.task(name="t", throws=(Expected,), bind=True, shared=False)
    def task(self: Any, kind: str) -> None:
        if kind == "retry":
            raise self.retry(exc=ValueError("later"), countdown=60)
        if kind != "ok":
            raise {"throws": Expected("x"), "ignore": Ignore(), "reject": Reject("x")}[kind]

    for kind in ("ok", "throws", "ignore", "reject", "retry"):
        run(app, task, kind, kind)
    assert events(celery) == []


def test_the_last_retry_makes_the_event(celery: mothtrap.MemoryTransport, app: Celery) -> None:
    @app.task(name="t", max_retries=1, bind=True, shared=False)
    def task(self: Any) -> None:
        raise self.retry(exc=ValueError("later"), countdown=60)

    run(app, task, retries=0)
    assert events(celery) == []
    run(app, task, retries=1)
    assert only_event(celery)["exceptions"][0]["type"] == "ValueError"


@pytest.mark.parametrize("scrub", [True, False])
@pytest.mark.parametrize("linked", [False, True])
def test_the_last_retry_never_sends_the_arguments(
    memory: mothtrap.MemoryTransport, app: Celery, linked: bool, scrub: bool
) -> None:
    mothtrap.init(
        transport=memory, logging_event_level=40, send_exception_properties=True, scrub=scrub
    )

    @app.task(name="mail.send", bind=True, max_retries=0, shared=False)
    def send(self: Any, *names: str) -> None:
        try:
            self.retry(countdown=0)
        except self.MaxRetriesExceededError as error:
            logging.getLogger("app").warning("The task failed: %s", error)
            logging.getLogger("app").error("The task failed: %r", error, extra={"why": error})
            if linked:
                raise ValueError("no mail") from error
            raise

    private = "-".join(["private", "value"])
    run(app, send, "t-1", private, private + "\n[2]")
    logged, failed = events(memory)
    assert private not in json.dumps([logged, failed])
    assert failed["exceptions"][-1]["message"] == "Can't retry mail.send[t-1]"
    assert failed["breadcrumbs"][0]["message"] == "The task failed: Can't retry mail.send[t-1]"
    assert "Can't retry mail.send[t-1]" in logged["message"]["formatted"]


def test_an_exception_that_pickle_cannot_write(
    celery: mothtrap.MemoryTransport, app: Celery
) -> None:
    class Odd(Exception):
        def __init__(self, first: str, second: str) -> None:
            super().__init__(f"{first} {second}")
            self.function = lambda: None

    @app.task(name="t", shared=False)
    def task() -> None:
        raise Odd("a", "b")

    run(app, task)
    [error] = only_event(celery)["exceptions"]
    assert (error["type"], error["message"]) == ("Odd", "a b")


@pytest.mark.parametrize("how", ["capture", "log"])
def test_a_capture_in_on_failure_makes_no_second_event(
    celery: mothtrap.MemoryTransport, app: Celery, how: str
) -> None:
    class Odd(Exception):
        """Celery gives a copy of it to on_failure(), because pickle cannot write it."""

        def __init__(self, first: str, second: str) -> None:
            super().__init__(f"{first} {second}")
            self.function = lambda: None

    class Base(app.Task):  # type: ignore[misc]
        def on_failure(self, exc: Exception, *_: Any) -> None:
            if how == "capture":
                mothtrap.capture_exception(exc)
            else:
                logging.getLogger("app").error("failed", exc_info=exc)

    @app.task(name="t", base=Base, shared=False)
    def task(kind: str) -> None:
        raise Odd("a", "b") if kind == "odd" else ValueError("a b")

    run(app, task, "t-1", "odd")
    run(app, task, "t-2", "plain")
    assert [event["transaction"] for event in events(celery)] == ["t", "t"]
    first, second = events(celery)
    assert first["tags"]["celery_task_id"] == "t-1"
    assert second["exceptions"][0]["message"] == "a b"


def test_an_exception_that_the_task_captured(celery: mothtrap.MemoryTransport, app: Celery) -> None:
    @app.task(name="t", shared=False)
    def task() -> None:
        try:
            raise ValueError("x")
        except ValueError as error:
            mothtrap.capture_exception(error)
            raise

    run(app, task)
    assert only_event(celery)["exceptions"][0]["mechanism"]["handled"] is True


def test_a_soft_time_limit_groups_by_the_task(
    celery: mothtrap.MemoryTransport, app: Celery
) -> None:
    @app.task(name="t", shared=False)
    def task(own: bool) -> None:
        if own:
            mothtrap.set_fingerprint(["mine"])
        raise SoftTimeLimitExceeded()

    run(app, task, "t-1", False)
    run(app, task, "t-2", True)
    first, second = events(celery)
    assert first["fingerprint"] == ["SoftTimeLimitExceeded", "t"]
    assert second["fingerprint"] == ["mine"]


# The scope


def dirty() -> None:
    mothtrap.set_user({"id": 1})
    mothtrap.set_tag("leak", "yes")
    mothtrap.set_extra("leak", "yes")
    mothtrap.set_context("leak", {"a": 1})
    mothtrap.set_fingerprint(["leak"])
    mothtrap.set_level("fatal")
    mothtrap.add_breadcrumb("leak")


@pytest.mark.parametrize(
    "error", [None, ValueError(), Ignore(), SystemExit(1), KeyboardInterrupt()]
)
def test_a_task_never_gets_the_scope_of_the_task_before(
    memory: mothtrap.MemoryTransport, app: Celery, error: BaseException | None
) -> None:
    @app.task(name="t", shared=False)
    def first() -> None:
        dirty()
        if error is not None:
            raise error

    @app.task(name="next", shared=False)
    def second() -> None:
        mothtrap.capture_message("second")

    mothtrap.init(transport=memory)
    mothtrap.set_tag("service", "shop")
    mothtrap.add_breadcrumb("from the start of the worker")
    signals.worker_init.send(sender=None)
    with contextlib.suppress(SystemExit, KeyboardInterrupt):
        run(app, first)
    # Between two tasks, for example in the log lines of the worker.
    dirty()
    assert mothtrap.flush(5.0)
    memory.clear()
    run(app, second, "t-2")
    event = only_event(memory)
    assert event["tags"] == {"service": "shop", "celery_task_id": "t-2"}
    assert "leak" not in json.dumps(event)
    assert not {"user", "extra", "fingerprint", "breadcrumbs"} & set(event)
    assert event["level"] == "info"


def test_a_task_that_never_ended_leaves_nothing(
    celery: mothtrap.MemoryTransport, app: Celery
) -> None:
    @app.task(name="t", shared=False)
    def task() -> None:
        mothtrap.capture_message("x")

    signals.worker_init.send(sender=None)
    signals.task_prerun.send(sender=task, task_id="lost", task=task, args=(), kwargs={})
    dirty()
    run(app, task, "t-2")
    event = only_event(celery)
    assert "leak" not in json.dumps(event)
    assert event["tags"] == {"celery_task_id": "t-2"}


@pytest.fixture
def tenant() -> Iterator[list[str]]:
    """A receiver of the app that connects before the SDK and sets the data of the task."""
    names: list[str] = []

    def receiver(**_: Any) -> None:
        if names:
            mothtrap.set_tag("tenant", names[0])
            mothtrap.set_user({"id": names[0]})
            mothtrap.add_breadcrumb(names.pop(0))

    signals.task_prerun.disconnect(dispatch_uid="mothtrap")
    signals.task_prerun.connect(receiver, weak=False, dispatch_uid="app")
    yield names
    signals.task_prerun.disconnect(dispatch_uid="app")


@pytest.mark.parametrize("start", ["init", "worker", "child"])
def test_the_data_of_a_receiver_of_the_app(
    memory: mothtrap.MemoryTransport,
    app: Celery,
    monkeypatch: pytest.MonkeyPatch,
    tenant: list[str],
    start: str,
) -> None:
    @app.task(name="t", shared=False)
    def task() -> None:
        mothtrap.capture_message("x")
        dirty()

    if start == "child":
        # An app of Django calls init() in each child, after worker_process_init.
        monkeypatch.setattr(integration, "_in_pool_process", lambda: True)
    mothtrap.init(transport=memory)
    mothtrap.set_tag("service", "shop")
    if start == "worker":
        signals.worker_init.send(sender=None)
    tenant.extend(["first", "second"])
    for task_id in ("t-1", "t-2", "t-3"):
        run(app, task, task_id)
        dirty()
    first, second, third = events(memory)
    service = {} if start == "init" else {"service": "shop"}
    for name, event in (("first", first), ("second", second)):
        assert event["tags"] == {
            **service,
            "tenant": name,
            "celery_task_id": event["tags"]["celery_task_id"],
        }
        assert event["user"] == {"id": name}
        assert [crumb["message"] for crumb in event["breadcrumbs"]] == [name]
    assert third["tags"] == {**service, "celery_task_id": "t-3"}
    assert not {"user", "breadcrumbs"} & set(third)
    assert "leak" not in json.dumps([first, second, third])


def test_an_init_inside_a_task_keeps_no_data_of_the_task(
    memory: mothtrap.MemoryTransport, app: Celery, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(integration, "_in_pool_process", lambda: True)
    for name in ("task_prerun", "task_postrun"):
        getattr(signals, name).disconnect(dispatch_uid="mothtrap")

    @app.task(name="t", shared=False)
    def task(kind: str) -> None:
        if kind == "first":
            mothtrap.init(transport=memory)
            dirty()
        mothtrap.capture_message(kind)

    run(app, task, "t-1", "first")
    run(app, task, "t-2", "second")
    second = events(memory)[1]
    assert "leak" not in json.dumps(second)
    assert second["tags"] == {"celery_task_id": "t-2"}


def test_an_eager_task_gives_the_scope_back(celery: mothtrap.MemoryTransport, app: Celery) -> None:
    @app.task(name="inner", shared=False)
    def inner() -> None:
        mothtrap.set_tag("inner", "yes")
        raise ValueError("inner")

    @app.task(name="outer", shared=False)
    def outer() -> None:
        mothtrap.set_tag("outer", "yes")
        inner.apply()
        mothtrap.capture_message("outer")

    with mothtrap.new_scope():
        mothtrap.set_user({"id": 7})
        before = get_current_scope()
        outer.apply()
        assert get_current_scope() is before
    first, second = events(celery)
    assert first["transaction"] == "inner"
    assert (first["tags"]["outer"], first["tags"]["inner"], first["user"]) == (
        "yes",
        "yes",
        {"id": "7"},
    )
    assert second["transaction"] == "outer"
    assert "inner" not in second["tags"]


def test_the_lines_of_a_task_logger_are_breadcrumbs(
    celery: mothtrap.MemoryTransport, app: Celery
) -> None:
    @app.task(name="t", shared=False)
    def task() -> None:
        get_task_logger("shop.mail").warning("almost")
        raise ValueError("no")

    # A worker does this in its log setup.
    logger = logging.getLogger("celery.task")
    old, logger.propagate = logger.propagate, False
    try:
        run(app, task)
    finally:
        logger.propagate = old
    assert [crumb["message"] for crumb in only_event(celery)["breadcrumbs"]] == ["almost"]


# The parent process of a pool


@pytest.mark.parametrize("order", [("text",), ("text", None), (None, "text")])
def test_one_event_for_a_hard_time_limit(
    celery: mothtrap.MemoryTransport, app: Celery, order: tuple[str | None, ...]
) -> None:
    @app.task(name="t", shared=False)
    def task() -> None:
        pass

    dirty()
    for task_id in ("t-1", "t-1", "t-2"):
        for traceback in order:
            signals.task_failure.send(
                sender=task, task_id=task_id, exception=TimeLimitExceeded(3), traceback=traceback
            )
    found = events(celery)
    assert [event["tags"]["celery_task_id"] for event in found] == ["t-1", "t-1", "t-2"]
    assert found[0]["fingerprint"] == ["TimeLimitExceeded", "t"]
    assert found[0]["transaction"] == "t"
    assert "leak" not in json.dumps(found)


def test_the_sdk_remembers_a_fixed_number_of_time_limits(
    celery: mothtrap.MemoryTransport, app: Celery, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(integration, "_MAX_TIMEOUTS", 3)

    @app.task(name="t", shared=False)
    def task() -> None:
        pass

    for number in range(5):
        signals.task_failure.send(
            sender=task, task_id=f"t-{number}", exception=TimeLimitExceeded(3), traceback="text"
        )
    assert list(integration._timeouts) == ["t-2", "t-3", "t-4"]
    assert len(events(celery)) == 5


@pytest.mark.parametrize("error", [Ignore(), Reject("x"), Retry("x")])
def test_the_normal_exceptions_of_celery_make_no_event(
    celery: mothtrap.MemoryTransport, app: Celery, error: Exception
) -> None:
    @app.task(name="t", shared=False)
    def task() -> None:
        pass

    for signal_name in ("task_failure", "task_internal_error"):
        getattr(signals, signal_name).send(sender=task, task_id="t-1", exception=error)
    assert events(celery) == []


def test_a_child_process_sends_each_event_at_once(
    memory: mothtrap.MemoryTransport, monkeypatch: pytest.MonkeyPatch
) -> None:
    def sends_at_once(client: mothtrap.Client) -> bool:
        assert client._worker is not None
        return client._worker.sends_at_once

    monkeypatch.setattr(integration, "_is_child", False)
    client = mothtrap.init(transport=memory)
    assert not sends_at_once(client)
    # init() in the main process, and then the start of the child.
    signals.worker_process_init.send(sender=None)
    assert sends_at_once(client)
    # init() in a receiver of worker_process_init.
    assert sends_at_once(mothtrap.init(transport=memory))
    monkeypatch.setattr(integration, "_is_child", False)
    monkeypatch.setattr(integration, "_in_pool_process", lambda: True)
    assert sends_at_once(mothtrap.init(transport=memory))


def test_a_lost_child_process(celery: mothtrap.MemoryTransport, app: Celery) -> None:
    @app.task(name="t", shared=False)
    def task() -> None:
        pass

    error = WorkerLostError("Worker exited prematurely: signal 9 (SIGKILL) Job: 5.")
    signals.task_failure.send(sender=task, task_id="t-1", exception=error, traceback="")
    assert only_event(celery)["fingerprint"] == ["WorkerLostError", "t"]


# The connection


def test_the_integration_obeys_register_error_handlers(
    memory: mothtrap.MemoryTransport, app: Celery
) -> None:
    @app.task(name="t", shared=False)
    def task() -> None:
        raise ValueError("no")

    mothtrap.init(transport=memory, register_error_handlers=False)
    run(app, task)
    assert events(memory) == []
    integration.setup()
    run(app, task)
    assert only_event(memory)["transaction"] == "t"


def test_two_calls_connect_one_time(memory: mothtrap.MemoryTransport) -> None:
    mothtrap.init(transport=memory)
    client = mothtrap.init(transport=memory)
    integration.setup()
    integration.setup()
    assert client.integration_names.count("celery") == 1
    assert len(client._processors) == 1
    for name in integration._RECEIVERS:
        keys = [key[0] for key, _ in getattr(signals, name).receivers]
        assert keys.count("mothtrap") == 1, name


def test_an_app_with_no_celery_does_not_import_it() -> None:
    code = (
        "import sys, mothtrap; mothtrap.init(transport=mothtrap.MemoryTransport());"
        "sys.exit(any(name.split('.')[0] in ('celery', 'billiard') for name in sys.modules))"
    )
    assert subprocess.run([sys.executable, "-c", code], timeout=60, check=False).returncode == 0


# The end of a child


def test_an_outage_stops_only_the_first_child(monkeypatch: pytest.MonkeyPatch) -> None:
    waits: list[float] = []

    class Client:
        options = mothtrap.Options(shutdown_timeout=2.0, outage_pause=60.0)
        has_unsent = True
        is_paused = False
        answer = False

        def flush_before_exit(self, timeout: float) -> bool:
            waits.append(timeout)
            return self.answer

    client = Client()
    outage = SharedOutage()
    outage.share()
    monkeypatch.setattr(integration, "_outage", outage)
    monkeypatch.setattr(integration, "_client", lambda: client)
    for _ in range(3):
        integration._on_process_shutdown()
    client.answer = True
    integration._on_process_shutdown()
    # The SDK dropped the event, so the queue is empty, and this is an outage.
    client.is_paused = True
    integration._on_process_shutdown()
    integration._on_process_shutdown()
    expected = [2.0, 0.0, 0.0, 0.0, 2.0, 0.0] if hasattr(os, "fork") else [2.0] * 6
    assert waits == expected


# The soft time limit rises at a random line, also at a line of the SDK


class Limited:
    """The time limit rises in the code of the app that the SDK calls."""

    def __repr__(self) -> str:
        raise SoftTimeLimitExceeded()

    __str__ = __repr__


class LimitedError(Exception):
    def __str__(self) -> str:
        raise SoftTimeLimitExceeded()


def _log(value: object) -> None:
    logging.getLogger("app").error("%s", value)


@pytest.mark.parametrize(
    "call",
    [
        lambda: mothtrap.capture_exception(LimitedError()),
        lambda: mothtrap.capture_event({"message": "x", "extra": {"a": Limited()}}),
        lambda: mothtrap.capture_event({"message": "x", "extra": {Limited(): 1}}),
        lambda: mothtrap.capture_event({"message": "x", "contexts": {"a": {"b": [Limited()]}}}),
        lambda: mothtrap.capture_message("{a}", params={"a": Limited()}),
        lambda: mothtrap.add_breadcrumb("x", data={"a": Limited()}),
        lambda: mothtrap.set_tag("a", Limited()),
        lambda: _log(Limited()),
    ],
)
def test_a_time_limit_inside_the_sdk_reaches_the_task(
    celery: mothtrap.MemoryTransport, call: Any
) -> None:
    with pytest.raises(SoftTimeLimitExceeded):
        call()
    # The SDK works after it.
    assert mothtrap.capture_message("later") is not None


# These modules run no code in the thread of a task: the worker thread, the start of the SDK
# and the servers.
NOT_IN_A_TASK = {
    *("transport.py", "_http.py", "options.py", "_git.py", "_fork.py"),
    *("asgi.py", "wsgi.py", "flask.py"),
}


def test_each_broad_except_lets_the_time_limit_pass() -> None:
    """The signal can arrive at each line, and the tests above reach only some of them."""
    found = []
    for path in sorted((ROOT / "src").rglob("*.py")):
        if path.name in NOT_IN_A_TASK:
            continue
        for block in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
            if not isinstance(block, ast.Try):
                continue
            kinds = [ast.unparse(item.type) if item.type else "" for item in block.handlers]
            for kind, handler in zip(kinds, block.handlers, strict=True):
                is_broad = kind == "" or "Exception" in kind.strip("()").split(", ")
                if is_broad and not kinds[0].endswith("time_limits"):
                    found.append(f"{path.name}:{handler.lineno}")
    assert found == []


@pytest.mark.parametrize("error", [SoftTimeLimitExceeded, ValueError])
def test_the_sdk_does_not_keep_the_soft_time_limit(
    celery: mothtrap.MemoryTransport, monkeypatch: pytest.MonkeyPatch, error: type[Exception]
) -> None:
    def rise(*args: object) -> Any:
        raise error()

    monkeypatch.setattr("mothtrap.client.format_time", rise)
    monkeypatch.setattr("mothtrap.event.format_time", rise)
    monkeypatch.setattr("mothtrap.api.writable_scope", rise)
    logger = logging.getLogger("tests.limit")
    monkeypatch.setattr(logger, "level", logging.INFO)
    for call in (
        lambda: mothtrap.add_breadcrumb("x"),
        lambda: mothtrap.set_tag("a", 1),
        lambda: mothtrap.capture_message("x"),
        lambda: mothtrap.capture_exception(KeyError()),
        lambda: logger.info("x"),
        lambda: logger.error("x"),
    ):
        if error is ValueError:
            call()
        else:
            with pytest.raises(SoftTimeLimitExceeded):
                call()


# Real workers with a broker in a folder

WORKER_APP = """
import json, os, sys, time
import mothtrap
from celery import Celery
from celery.exceptions import Ignore

folder = os.environ["TEST_FOLDER"]
if "TEST_URL" in os.environ:
    mothtrap.init(os.environ["TEST_URL"], os.environ["TEST_KEY"], logging_event_level=40)
    mothtrap.set_tag("service", "shop")
app = Celery("worker_app", broker="filesystem://")
app.conf.update(
    task_ignore_result=True,
    broker_transport_options={
        "data_folder_in": folder, "data_folder_out": folder, "control_folder": folder,
        "polling_interval": 0.02,
    },
)

@app.task(bind=True, name="t", soft_time_limit=None)
def t(self, kind):
    # The tasks before this one must leave nothing here.
    from mothtrap.scope import get_current_scope
    scope = get_current_scope()
    if "leak" in json.dumps([scope.tags, scope.extra, scope.user, list(scope.breadcrumbs)]):
        mothtrap.capture_message("LEAK")
    mothtrap.set_tag("leak", kind)
    mothtrap.set_user({"id": "leak"})
    mothtrap.add_breadcrumb("leak")
    with open(folder + "/runs.txt", "a") as file:
        file.write(kind + "\\n")
    if kind == "slow":
        time.sleep(1)
    if kind == "limit":
        time.sleep(20)
    if kind == "ignore":
        raise Ignore()
    if kind != "ok":
        raise ValueError(kind)
"""


@contextlib.contextmanager
def worker(folder: Path, url: str, *options: str) -> Iterator[subprocess.Popen[bytes]]:
    (folder / "worker_app.py").write_text(WORKER_APP, encoding="utf-8")
    env = {**os.environ, "TEST_FOLDER": str(folder), "TEST_URL": url, "TEST_KEY": SERVER_KEY}
    env["PYTHONPATH"] = os.pathsep.join([str(folder), str(ROOT / "src")])
    command = [sys.executable, "-W", "ignore", "-m", "celery", "-A", "worker_app", "worker"]
    quiet = ["--without-mingle", "--without-gossip", "--without-heartbeat", "-l", "INFO"]
    log = folder / "worker.log"
    with log.open("wb") as output:
        process = subprocess.Popen(
            [*command, *quiet, *options], env=env, cwd=folder, stdout=output, stderr=output
        )
    try:
        wait_for(lambda: " ready." in log.read_text(encoding="utf-8"), process)
        yield process
    finally:
        if process.poll() is None:
            process.send_signal(signal.SIGTERM)
            try:
                process.wait(30)
            except subprocess.TimeoutExpired:
                process.kill()
                process.wait()


def wait_for(condition: Any, process: subprocess.Popen[bytes] | None = None) -> None:
    end = time.monotonic() + 40
    while not condition():
        assert time.monotonic() < end
        assert process is None or process.poll() is None
        time.sleep(0.02)


def send(folder: Path, kinds: list[str], **options: Any) -> None:
    app = Celery("sender", broker="filesystem://", set_as_current=False)
    # The worker stops when it reads a message that is not complete, so move each full file.
    outbox = folder / "outbox"
    outbox.mkdir(exist_ok=True)
    app.conf.broker_transport_options = {
        "data_folder_in": str(folder),
        "data_folder_out": str(outbox),
        "control_folder": str(folder),
    }
    for kind in kinds:
        app.send_task("t", args=[kind], **(options if kind == "limit" else {}))
        for message in outbox.iterdir():
            message.replace(folder / message.name)


def runs(folder: Path) -> list[str]:
    path = folder / "runs.txt"
    return path.read_text(encoding="utf-8").split() if path.exists() else []


posix_only = pytest.mark.skipif(sys.platform == "win32", reason="the prefork pool needs a fork")


@posix_only
@pytest.mark.parametrize(
    "options",
    [
        ("-P", "prefork", "-c", "2"),
        ("-P", "prefork", "-c", "2", "--max-tasks-per-child=1"),
        ("-P", "threads", "-c", "2"),
        ("-P", "solo"),
        ("-P", "gevent", "-c", "4"),
    ],
    ids=["prefork", "one-task-per-child", "threads", "solo", "gevent"],
)
def test_a_worker_loses_no_event_and_mixes_no_scope(
    tmp_path: Path, options: tuple[str, ...]
) -> None:
    kinds = ["ok", "a", "ignore", "b", "ok", "c"]
    with mothtrap_server() as (url, found):
        with worker(tmp_path, url, *options):
            send(tmp_path, kinds)
            wait_for(lambda: len(runs(tmp_path)) == len(kinds))
            # The worker stops while this task runs.
            send(tmp_path, ["slow"])
            wait_for(lambda: "slow" in runs(tmp_path))
        names = Counter(
            event["exceptions"][0]["message"] for event in found if "exceptions" in event
        )
    assert names == Counter(["a", "b", "c", "slow"])
    assert len(found) == 4
    for event in found:
        assert event["transaction"] == "t"
        assert event["tags"]["service"] == "shop"


@posix_only
def test_the_hard_time_limit_of_a_worker_makes_one_event(tmp_path: Path) -> None:
    with mothtrap_server() as (url, found), worker(tmp_path, url, "-P", "prefork", "-c", "1"):
        send(tmp_path, ["limit", "after"], time_limit=1)
        wait_for(lambda: len(found) == 2)
        time.sleep(0.5)
    types = [event["exceptions"][0]["type"] for event in found]
    assert sorted(types) == ["TimeLimitExceeded", "ValueError"]

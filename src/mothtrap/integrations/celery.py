"""Captures the failed tasks of Celery, and gives each task its own scope.

It uses only the public signals of Celery. ``mothtrap.init()`` connects them when the
app already imported Celery. If ``init()`` runs before that import, call ``setup()``.

- A task starts with the clean scope of its worker. It never starts with the scope of
  the task before it. The tags that the app sets at the start of a worker, or in a
  receiver of ``worker_process_init``, are in the clean scope.
- A failed task makes one event. ``Retry``, ``Ignore``, ``Reject`` and the exceptions in
  ``throws`` make none. The arguments of the task never go out.
- The parent process of a pool captures what the child cannot: a hard time limit and a
  lost child process.
- The receiver of ``task_prerun`` of the SDK always runs first. Thus the tags and the user
  that a receiver of the app sets there are in the scope of the task.
"""

from __future__ import annotations

import logging
import mmap
import os
import struct
import sys
import time
from collections import OrderedDict
from contextvars import ContextVar
from typing import Any

from celery import current_task, signals
from celery.exceptions import (
    Ignore,
    Reject,
    Retry,
    SoftTimeLimitExceeded,
    TimeLimitExceeded,
    WorkerLostError,
)

from mothtrap import _fork, _logger
from mothtrap._app_data import CAPTURED_MARKER, attributes
from mothtrap.scope import Scope, get_current_scope, isolated_copy, store_scope, use_scope

_logger.time_limits = (SoftTimeLimitExceeded,)

_UID = "mothtrap"
_MECHANISM = {"type": "celery", "handled": False}
_MAX_TIMEOUTS = 1000


class _Run:
    """A task that runs now in this context."""

    __slots__ = ("before", "name", "outer", "task_id")

    def __init__(self, task_id: Any, name: str, before: Scope | None, outer: _Run | None) -> None:
        self.task_id = task_id
        self.name = name
        # An eager task runs in another request or task. Its scope comes back at the end.
        self.before = before
        self.outer = outer


_run: ContextVar[_Run | None] = ContextVar("mothtrap_celery_task", default=None)

# The scope that each task starts with. None before the start of a worker.
_base: Scope | None = None
# True after the first task of this process. Then the current scope is not clean.
_has_run = False
_explicit = False
_is_child = False
# The tasks with a hard time limit that already have an event, and what told about it.
_timeouts: OrderedDict[Any, str] = OrderedDict()


class _Outage:
    """The end of the current outage, for all the child processes of a worker.

    With ``--max-tasks-per-child=1``, each child lives for one task. A child that waits for
    Mothtrap at its end makes the tasks slow, and the next child does not know about it.
    """

    def __init__(self) -> None:
        self._memory: mmap.mmap | None = None

    def share(self) -> None:
        if self._memory is None and hasattr(os, "fork"):
            # The children of a fork see the same memory.
            self._memory = mmap.mmap(-1, 8)

    def set(self, seconds: float) -> None:
        if self._memory is not None:
            until = time.monotonic() + seconds if seconds else 0.0
            self._memory[:] = struct.pack("d", until)

    def is_active(self) -> bool:
        if self._memory is None:
            return False
        return bool(struct.unpack("d", self._memory[:])[0] > time.monotonic())


_outage = _Outage()


def setup() -> None:
    """Connects the signals. ``init()`` does it when the app imported Celery before."""
    global _explicit
    from mothtrap.api import get_client

    _explicit = True
    connect(get_client())


def is_explicit() -> bool:
    """Internal. True when the app called ``setup()``."""
    return _explicit


def connect(client: Any) -> None:
    """Connects the signals one time, and prepares the client."""
    global _has_run
    if current_task:
        # init() runs in a task. The current scope is not clean for the next task.
        _has_run = True
    for name, receiver in _RECEIVERS.items():
        getattr(signals, name).connect(receiver, weak=False, dispatch_uid=_UID)
    _put_first(signals.task_prerun)
    if client is None or "celery" in client.integration_names:
        return
    client.add_integration("celery")
    client.add_event_processor(_add_fingerprint)
    if _is_child or _in_pool_process():
        client.send_at_once()


def _put_first(signal: Any) -> None:
    """Puts the receiver before the receivers of the app and of Django.

    Celery has no function for it. ``connect()`` always adds a receiver at the end.
    """
    with signal.lock:
        receivers = list(signal.receivers)
        receivers.sort(key=lambda item: item[0][0] != _UID)
        # One step, because another thread can start a task now.
        signal.receivers[:] = receivers
        signal.sender_receivers_cache.clear()


def _connect_last(*names: str) -> None:
    """Puts a receiver after the receivers of the app."""
    for name in names:
        signal = getattr(signals, name)
        signal.disconnect(dispatch_uid=_UID)
        signal.connect(_RECEIVERS[name], weak=False, dispatch_uid=_UID)


def _client() -> Any:
    """The client, or None when the integration is off."""
    from mothtrap.api import get_client

    client = get_client()
    if client is None or not (_explicit or client.options.register_error_handlers):
        return None
    return client


def _in_pool_process() -> bool:
    billiard = sys.modules.get("billiard")
    return billiard is not None and billiard.current_process().name != "MainProcess"


# The scope of the worker


class _Child:
    def after_fork(self) -> None:
        # The scope of the parent can have data of a task, for example from a receiver
        # of task_received. A child that a task made keeps the scope of this task.
        if _base is not None and _run.get() is None:
            store_scope(_base.copy())


_child = _Child()
_fork.track(_child)


def _keep_base() -> None:
    global _base
    if not _has_run:
        _base = isolated_copy(get_current_scope())


def _on_worker_init(**_: Any) -> None:
    _outage.share()
    _connect_last("worker_process_init", "task_postrun")
    _keep_base()


def _on_worker_ready(**_: Any) -> None:
    _connect_last("task_postrun")
    _keep_base()


def _on_create_process(**_: Any) -> None:
    _connect_last("worker_process_init", "task_postrun")


def _on_process_init(**_: Any) -> None:
    global _is_child
    _is_child = True
    _keep_base()
    client = _client()
    if client is not None:
        client.send_at_once()


def _base_scope() -> Scope:
    global _base
    if _base is None:
        # The app called init() in its own receiver of worker_process_init, as each app of
        # Django does. Before the first task of the process, the scope is clean.
        clean = not _has_run and _in_pool_process()
        _base = isolated_copy(get_current_scope()) if clean else Scope()
    return _base


# One task


def _task_scope(scope: Scope, task: Any, task_id: Any, request: Any = None) -> Scope:
    name = str(getattr(task, "name", None) or "unknown")
    scope.set_transaction(name)
    scope.set_tag("celery_task_id", task_id)
    job: dict[str, Any] = {"name": name, "id": str(task_id)}
    if request is not None:
        retries = getattr(request, "retries", None)
        if isinstance(retries, int):
            job["attempts"] = retries + 1
        limit = getattr(task, "max_retries", None)
        if isinstance(limit, int):
            job["max_tries"] = limit + 1
        delivery = getattr(request, "delivery_info", None) or {}
        queue = delivery.get("routing_key")
        # For another exchange, the routing key is not the name of the queue.
        if queue and delivery.get("exchange") in ("", None, queue):
            job["queue"] = str(queue)
    scope.contexts["job"] = job
    return scope


def _on_prerun(sender: Any = None, task_id: Any = None, task: Any = None, **_: Any) -> None:
    global _has_run
    if _client() is None:
        return
    task = sender if task is None else task
    request = getattr(task, "request", None)
    name = str(getattr(task, "name", None) or "unknown")
    if getattr(request, "is_eager", False):
        before = get_current_scope()
        scope = store_scope(before.copy())
        _run.set(_Run(task_id, name, before, _run.get()))
    else:
        scope = store_scope(isolated_copy(_base_scope()))
        _has_run = True
        _run.set(_Run(task_id, name, None, None))
    _task_scope(scope, task, task_id, request)


def _on_postrun(sender: Any = None, task_id: Any = None, **_: Any) -> None:
    run = _find(task_id)
    if run is None:
        return
    try:
        error = sys.exc_info()[1]
        if error is not None and _is_gevent_timeout(error):
            # The time limit of the pool gevent. Celery 5.3 sends no signal for it.
            _remember_timeout(task_id, "greenlet")
            client = _client()
            if client is not None:
                client.capture_exception(error, mechanism=_MECHANISM)
    finally:
        _run.set(run.outer)
        store_scope(_base_scope().copy() if run.before is None else run.before)


def _find(task_id: Any) -> _Run | None:
    run = _run.get()
    while run is not None and run.task_id != task_id:
        run = run.outer
    return run


# The failures


def _on_failure(
    sender: Any = None,
    task_id: Any = None,
    exception: Any = None,
    traceback: Any = None,
    **_: Any,
) -> None:
    client = _client()
    if client is None or not isinstance(exception, BaseException):
        return
    if _find(task_id) is not None:
        # Celery gives a copy when pickle cannot write the exception. The real one has
        # the correct type and message.
        raised = sys.exc_info()[1]
        error = exception if raised is None else raised
        if exception is not error and client.was_captured(exception):
            return  # The app captured the copy in on_failure().
        if _is_failure(sender, error):
            client.capture_exception(error, mechanism=_MECHANISM)
            mark = attributes(error).get(CAPTURED_MARKER)
            if mark is not None and exception is not error:
                attributes(exception)[CAPTURED_MARKER] = mark
        return
    # The parent process, or an error of Celery outside the task.
    if CAPTURED_MARKER in attributes(exception) or not _is_failure(sender, exception):
        return
    if isinstance(exception, TimeLimitExceeded):
        # Celery 5.7 sends two signals for one time limit: the end of the job has a text as
        # its traceback, and the time limit has an object. Celery 5.3 sends only the first.
        kind = "job" if isinstance(traceback, str) else "limit"
        if _timeouts.pop(task_id, kind) != kind:
            return
        _remember_timeout(task_id, kind)
    scope = _task_scope(isolated_copy(_base_scope()), sender, task_id)
    name = str(getattr(sender, "name", None) or "unknown")
    token = _run.set(_Run(task_id, name, None, None))
    try:
        with use_scope(scope):
            client.capture_exception(exception, mechanism=_MECHANISM)
    finally:
        _run.reset(token)


def _is_failure(task: Any, error: BaseException) -> bool:
    if isinstance(error, (Retry, Ignore, Reject)):
        return False
    throws = getattr(task, "throws", None)
    try:
        return not (throws and isinstance(error, throws))
    except TypeError:
        return True


def _remember_timeout(task_id: Any, kind: str) -> None:
    _timeouts[task_id] = kind
    if len(_timeouts) > _MAX_TIMEOUTS:
        _timeouts.popitem(last=False)


def _is_gevent_timeout(error: BaseException) -> bool:
    timeout = getattr(sys.modules.get("gevent"), "Timeout", None)
    return timeout is not None and isinstance(error, timeout)


def _add_fingerprint(event: dict[str, Any], hint: dict[str, Any]) -> dict[str, Any]:
    """Groups the time limits and the lost child processes by the name of the task.

    A time limit stops the task at a random line. The message of a lost child has the
    number of the job. Without this, each one makes an issue of its own.
    """
    run = _run.get()
    error = hint.get("exception")
    if run is None or "fingerprint" in event:
        return event
    if isinstance(error, (SoftTimeLimitExceeded, TimeLimitExceeded, WorkerLostError)):
        event["fingerprint"] = [type(error).__name__, run.name]
    elif isinstance(error, BaseException) and _is_gevent_timeout(error):
        event["fingerprint"] = ["TimeLimitExceeded", run.name]
    return event


_REQUEST_LINES = ("Hard time limit", "Soft time limit", "Task handler raised error")


def is_failure_record(record: logging.LogRecord) -> bool:
    """Internal. True for a log line of Celery about a failed task.

    The signal makes the event.
    """
    if _client() is None or not isinstance(record.msg, str):
        return False
    if record.name == "celery.app.trace":
        return bool(record.exc_info) and "data" in record.__dict__
    if record.name == "celery.worker.request":
        return record.msg.startswith(_REQUEST_LINES)
    return record.name == "multiprocessing" and record.msg.startswith("Process %r pid:%r exited")


def is_task_logger(name: str) -> bool:
    """Internal. True for the parent of the loggers of ``get_task_logger()``.

    Celery stops its records there, so they do not reach the root logger.
    """
    return name == "celery.task" and _client() is not None


# The end of a process


def _on_process_shutdown(**_: Any) -> None:
    """Sends the last events of a child. Celery ends it with ``os._exit()``."""
    client = _client()
    if client is None or not client.has_unsent:
        return
    limit = client.options.shutdown_timeout
    is_known = _outage.is_active()
    if client.flush_before_exit(0.0 if is_known else limit):
        _outage.set(0.0)
    elif not is_known:
        _outage.set(client.options.outage_pause)


def _on_worker_shutdown(**_: Any) -> None:
    client = _client()
    if client is not None:
        client.flush_before_exit()


_RECEIVERS: dict[str, Any] = {
    "worker_init": _on_worker_init,
    "worker_ready": _on_worker_ready,
    "worker_before_create_process": _on_create_process,
    "worker_process_init": _on_process_init,
    "worker_process_shutdown": _on_process_shutdown,
    "worker_shutdown": _on_worker_shutdown,
    "task_prerun": _on_prerun,
    "task_postrun": _on_postrun,
    "task_failure": _on_failure,
    "task_internal_error": _on_failure,
}

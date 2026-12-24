"""Captures the failed jobs of RQ, and gives each job its own scope.

RQ has no signals, so this module wraps some methods of its worker classes. ``init()``
does it when the app already imported RQ, as each RQ worker does. If ``init()`` runs
before that import, call ``setup()``.

- A job starts with the scope of its worker, with no user and no breadcrumbs. It never
  starts with the scope of the job before it.
- A failed job makes one event, when no retry is left. The arguments never go out.
- The default worker starts one child process for each job, and ends it with
  ``os._exit()``. The child sends its events before that.
- The command ``rq worker`` imports the module of the job only in the child. Then
  ``init()`` runs inside the job, and only the methods that RQ calls later are wrapped.
"""

from __future__ import annotations

import functools
import logging
import os
import re
from collections.abc import Callable
from typing import Any

from rq import Worker, get_current_job
from rq.timeouts import BaseTimeoutException

from mothtrap import _logger
from mothtrap._outage import SharedOutage
from mothtrap.scope import Scope, get_current_scope, isolated_copy, store_scope, use_scope

_logger.time_limits += (BaseTimeoutException,)

_MECHANISM = {"type": "rq", "handled": False}
_WRAPPED = "_mothtrap_wrapped"
# The start of the text that RQ makes for a job: "app.jobs.send(1, 2)".
_CALL = re.compile(r"[\w.]+(?=\()")

_outage = SharedOutage()
_explicit = False
# The scope from before a job that called init(). None when no such job runs.
_before: Scope | None = None


class LostWorkHorseError(Exception):
    """The child process of a job ended before the job did, for example with a signal."""


def setup() -> None:
    """Wraps the worker classes. ``init()`` does it when the app imported RQ before."""
    global _explicit
    from mothtrap.api import get_client

    _explicit = True
    connect(get_client())


def is_explicit() -> bool:
    """Internal. True when the app called ``setup()``."""
    return _explicit


def connect(client: Any) -> None:
    """Wraps the methods one time, and prepares the client."""
    global _before
    _outage.share()
    for name, wrapper in _WRAPPERS.items():
        # A method can be in Worker or in a parent class that SimpleWorker also has.
        owner = next((cls for cls in Worker.__mro__ if name in vars(cls)), None)
        if owner is not None and not hasattr(vars(owner)[name], _WRAPPED):
            setattr(owner, name, _wrap(vars(owner)[name], wrapper))
    if client is None or "rq" in client.integration_names:
        return
    client.add_integration("rq")
    job = get_current_job()
    if job is None or _before is not None or _client() is None:
        return
    scope = get_current_scope()
    if scope.contexts.get("job", {}).get("id") != str(job.id):
        # The tags that the app sets after init() are in the scope of this job only.
        _before = Scope()
        store_scope(_job_scope(isolated_copy(scope), job, _name(job)))


def _wrap(method: Callable[..., Any], wrapper: Callable[..., Any]) -> Callable[..., Any]:
    @functools.wraps(method)
    def run(self: Any, *args: Any, **kwargs: Any) -> Any:
        if _client() is None:
            return method(self, *args, **kwargs)
        return wrapper(method, self, *args, **kwargs)

    setattr(run, _WRAPPED, True)
    return run


def _client() -> Any:
    """The client, or None when the integration is off."""
    from mothtrap.api import get_client

    client = get_client()
    if client is None or not (_explicit or client.options.register_error_handlers):
        return None
    return client


# The methods


def _safely(function: Callable[..., Any], *args: Any) -> Any:
    """Calls a function of the SDK. A failure of the SDK never stops a worker."""
    try:
        return function(*args)
    except _logger.time_limits:
        raise
    except Exception as failure:
        client = _client()
        if client is not None:
            client.logger.failure("The RQ integration", failure)
        return None


def _perform_job(method: Callable[..., Any], worker: Any, job: Any, *args: Any, **kw: Any) -> Any:
    before = get_current_scope()
    _safely(_start_job, job)
    try:
        return method(worker, job, *args, **kw)
    finally:
        store_scope(before)
        _safely(_send, worker)


def _start_job(job: Any) -> None:
    store_scope(_job_scope(isolated_copy(get_current_scope()), job, _name(job)))


def _handle_exception(method: Callable[..., Any], worker: Any, job: Any, *exc_info: Any) -> Any:
    _safely(_capture, job, *exc_info)
    try:
        return method(worker, job, *exc_info)
    finally:
        _safely(_end_late_job, worker)


def _capture(job: Any, _: Any = None, error: Any = None, *args: Any) -> None:
    if not isinstance(error, BaseException) or _has_retry(job):
        return
    scope = get_current_scope().copy()
    if isinstance(error, BaseTimeoutException) and not scope.fingerprint:
        # A time limit stops the job at a random line.
        scope.set_fingerprint([type(error).__name__, _name(job)])
    with use_scope(scope):
        _client().capture_exception(error, mechanism=_MECHANISM)


def _after_job(method: Callable[..., Any], worker: Any, *args: Any, **kw: Any) -> Any:
    try:
        return method(worker, *args, **kw)
    finally:
        _safely(_end_late_job, worker)


def _handle_killed(method: Callable[..., Any], worker: Any, job: Any, *args: Any, **kw: Any) -> Any:
    status = kw.get("ret_val", args[1] if len(args) > 1 else None)
    _safely(_capture_killed, job, status)
    return method(worker, job, *args, **kw)


def _capture_killed(job: Any, status: Any) -> None:
    if _has_retry(job):
        return
    # The name in the data of the job is not for this process. To read it, RQ imports the
    # modules of the app, and then each later child has the old code of the app.
    found = _CALL.match(str(job.description or ""))
    name = found.group() if found else "unknown"
    scope = _job_scope(isolated_copy(get_current_scope()), job, name)
    scope.set_fingerprint([LostWorkHorseError.__name__, name])
    error = LostWorkHorseError(f"The child process of the job ended with {_cause(status)}.")
    with use_scope(scope):
        _client().capture_exception(error, mechanism=_MECHANISM)


_WRAPPERS: dict[str, Callable[..., Any]] = {
    "perform_job": _perform_job,
    "handle_exception": _handle_exception,
    "handle_job_success": _after_job,
    "handle_job_retry": _after_job,
    "handle_work_horse_killed": _handle_killed,
}


def _end_late_job(worker: Any) -> None:
    """The end of a job that called ``init()``. No wrapper of ``perform_job()`` runs."""
    global _before
    if _before is None:
        return
    _send(worker)
    if not worker.is_horse:
        store_scope(_before)
        _before = None


def _send(worker: Any) -> None:
    if worker.is_horse:
        _outage.finish_child(_client())


# The data of a job


def _name(job: Any) -> str:
    try:
        return str(job.func_name or "unknown")
    except _logger.time_limits:
        raise
    except Exception:
        return "unknown"  # RQ cannot read the data of the job.


def _job_scope(scope: Scope, job: Any, name: str) -> Scope:
    scope.set_transaction(name)
    scope.set_tag("rq_job_id", job.id)
    data = {"name": name, "id": str(job.id)}
    if job.origin:
        data["queue"] = str(job.origin)
    scope.contexts["job"] = data
    return scope


def _has_retry(job: Any) -> bool:
    """True when RQ runs the job again. RQ 1 prepares the retry before this call."""
    if (getattr(job, "retries_left", None) or 0) > 0:
        return True
    status = getattr(job, "_status", None)
    return status is not None and str(getattr(status, "value", status)) in ("queued", "scheduled")


def _cause(status: Any) -> str:
    if isinstance(status, int) and hasattr(os, "WIFSIGNALED"):
        if os.WIFSIGNALED(status):
            return f"signal {os.WTERMSIG(status)}"
        return f"exit code {os.WEXITSTATUS(status)}"
    return "no exit code"


def is_private_record(record: logging.LogRecord) -> bool:
    """Internal. True for a line of the RQ worker that has the arguments of a job.

    The line about a failed job has them in ``extra``. The lines about the start and the
    end of a job have them in the text. The integration makes the event.
    """
    if record.name != "rq.worker" or _client() is None:
        return False
    return record.levelno <= logging.INFO or "arguments" in record.__dict__

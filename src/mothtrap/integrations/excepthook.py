"""Captures the exceptions that no code catches.

``sys.excepthook`` gets the exceptions of the main thread, and
``threading.excepthook`` gets the exceptions of the other threads. Each hook
captures the exception first, then it calls the hook that the app had before.
Else a hook that logs the error makes the crash a handled event. The capture
only puts the event in the queue, so the traceback is not late. The hooks do
not wait for the send: the exit handler of the SDK does that, with one time
limit.
"""

from __future__ import annotations

import sys
import threading
from types import TracebackType
from typing import Any

from mothtrap import _logger
from mothtrap.scope import bound_scope

_installed = False
_previous_sys: Any = None
_previous_threading: Any = None


def _client() -> Any:
    from mothtrap.api import get_client

    return get_client()


def _capture(error: BaseException, mechanism: str) -> None:
    try:
        client = _client()
        if client is not None:
            client.capture_exception(
                error,
                level="error",
                mechanism={"type": mechanism, "handled": False},
                scope=bound_scope(error) if mechanism == "threading" else None,
            )
    except _logger.time_limits:
        raise
    except Exception:
        pass


def _sys_hook(
    error_type: type[BaseException], error: BaseException, tb: TracebackType | None
) -> None:
    previous = _previous_sys or sys.__excepthook__
    try:
        if not issubclass(error_type, KeyboardInterrupt):
            _capture(error, "excepthook")
    finally:
        previous(error_type, error, tb)


def capture_last() -> None:
    """Captures the exception that ended the program, when another hook got it.

    A library can replace ``sys.excepthook`` after ``init()``, for example to print the
    traceback in color. Python keeps the last exception in ``sys``. An interactive session
    also does it, for each error that the user typed.
    """
    if not _installed or sys.excepthook is _sys_hook or hasattr(sys, "ps1"):
        return
    error = getattr(sys, "last_exc", None)  # Python 3.12 and later.
    if error is None:
        error = getattr(sys, "last_value", None)
    if isinstance(error, BaseException) and not isinstance(error, (KeyboardInterrupt, SystemExit)):
        _capture(error, "excepthook")


def _threading_hook(args: threading.ExceptHookArgs) -> None:
    error = args.exc_value
    previous = _previous_threading or threading.__excepthook__
    try:
        if error is not None and not isinstance(error, SystemExit):
            _capture(error, "threading")
    finally:
        previous(args)


def install() -> None:
    """Installs both hooks one time. A second call does nothing."""
    global _installed, _previous_sys, _previous_threading
    if _installed:
        return
    _previous_sys = sys.excepthook
    _previous_threading = threading.excepthook
    sys.excepthook = _sys_hook
    threading.excepthook = _threading_hook
    _installed = True


def uninstall() -> None:
    """Puts back the hooks of the app, if no other code replaced them."""
    global _installed, _previous_sys, _previous_threading
    if not _installed:
        return
    if sys.excepthook is _sys_hook:
        sys.excepthook = _previous_sys or sys.__excepthook__
    if threading.excepthook is _threading_hook:
        threading.excepthook = _previous_threading or threading.__excepthook__
    _previous_sys = None
    _previous_threading = None
    _installed = False

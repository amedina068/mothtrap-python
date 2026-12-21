"""Captures the exceptions that no code catches.

``sys.excepthook`` gets the exceptions of the main thread, and
``threading.excepthook`` gets the exceptions of the other threads. Each hook
keeps the hook that the app had before, and calls it after the capture.
"""

from __future__ import annotations

import sys
import threading
from types import TracebackType
from typing import Any

_installed = False
_previous_sys: Any = None
_previous_threading: Any = None


def _client() -> Any:
    from mothtrap.api import get_client

    return get_client()


def _sys_hook(
    error_type: type[BaseException], error: BaseException, tb: TracebackType | None
) -> None:
    try:
        client = _client()
        if client is not None and not issubclass(error_type, KeyboardInterrupt):
            client.capture_exception(
                error, level="error", mechanism={"type": "excepthook", "handled": False}
            )
            # The process ends after this hook, so send the event now.
            client.flush(client.options.shutdown_timeout)
    except Exception:
        pass
    previous = _previous_sys or sys.__excepthook__
    previous(error_type, error, tb)


def _threading_hook(args: threading.ExceptHookArgs) -> None:
    try:
        client = _client()
        error = args.exc_value
        if client is not None and error is not None and not isinstance(error, SystemExit):
            client.capture_exception(
                error, level="error", mechanism={"type": "threading", "handled": False}
            )
    except Exception:
        pass
    previous = _previous_threading or threading.__excepthook__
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

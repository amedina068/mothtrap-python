"""The logger of the SDK for its own problems."""

from __future__ import annotations

import logging
import sys
import threading
from collections.abc import Callable
from contextvars import ContextVar

from mothtrap import _fork

LOGGER_NAME = "mothtrap"

_log = logging.getLogger(LOGGER_NAME)

# True while the SDK works in this thread or task: it prepares an event, or it
# writes its own log. A capture in that time is dropped. Thus a log line of the
# SDK never becomes an event, and a capture never starts another capture.
busy: ContextVar[bool] = ContextVar("mothtrap_busy", default=False)


class SdkLogger:
    """Logs the problems of the SDK itself.

    Each error message goes out one time for each process, so a broken setup
    does not fill the log. Debug messages go out only when the option
    ``debug`` is true.
    """

    def __init__(self, writer: Callable[[str], None] | None = None, debug: bool = False) -> None:
        self._writer = writer
        self._debug = debug
        self._seen: set[str] = set()
        self._lock = threading.Lock()
        _fork.track(self)
        if debug and writer is None:
            if not _log.handlers:
                handler = logging.StreamHandler(sys.stderr)
                handler.setFormatter(logging.Formatter("%(message)s"))
                _log.addHandler(handler)
            _log.setLevel(logging.DEBUG)

    def after_fork(self) -> None:
        self._lock = threading.Lock()

    @property
    def debug_enabled(self) -> bool:
        return self._debug

    def error(self, message: str, *, repeat: bool = False) -> None:
        """Logs a problem. With ``repeat``, the same message can go out again."""
        if not repeat:
            with self._lock:
                if message in self._seen:
                    return
                self._seen.add(message)
        self._write(logging.ERROR, message)

    def failure(self, what: str, error: BaseException) -> None:
        """Logs an exception that the SDK caught. The ``str()`` of it can fail."""
        try:
            text = str(error)
        except Exception:
            text = type(error).__name__
        self.error(f"{what} failed: {text}")

    def debug(self, message: str) -> None:
        if self._debug:
            self._write(logging.DEBUG, message)

    def _write(self, level: int, message: str) -> None:
        text = "[mothtrap] " + message
        token = busy.set(True)
        try:
            if self._writer is not None:
                self._writer(text)
            else:
                _log.log(level, text)
        except Exception:
            # The logger of the app failed. The SDK never throws into the app.
            pass
        finally:
            busy.reset(token)

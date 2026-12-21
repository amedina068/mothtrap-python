"""The logger of the SDK for its own problems."""

from __future__ import annotations

import logging
import sys
import threading
from collections.abc import Callable

LOGGER_NAME = "mothtrap"

_log = logging.getLogger(LOGGER_NAME)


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
        if debug and writer is None:
            if not _log.handlers:
                handler = logging.StreamHandler(sys.stderr)
                handler.setFormatter(logging.Formatter("%(message)s"))
                _log.addHandler(handler)
            _log.setLevel(logging.DEBUG)

    @property
    def debug_enabled(self) -> bool:
        return self._debug

    def error(self, message: str) -> None:
        with self._lock:
            if message in self._seen:
                return
            self._seen.add(message)
        self._write(logging.ERROR, message)

    def debug(self, message: str) -> None:
        if self._debug:
            self._write(logging.DEBUG, message)

    def _write(self, level: int, message: str) -> None:
        text = "[mothtrap] " + message
        try:
            if self._writer is not None:
                self._writer(text)
            else:
                _log.log(level, text)
        except Exception:
            # The logger of the app failed. The SDK never throws into the app.
            pass

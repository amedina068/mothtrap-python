"""The logger of the SDK for its own problems."""

from __future__ import annotations

import logging
import re
import sys
import weakref
from collections.abc import Callable

from mothtrap._marks import Marks

LOGGER_NAME = "mothtrap"

_log = logging.getLogger(LOGGER_NAME)

_FILTERED = "[Filtered]"
_KEY_FORM = re.compile(r"\b(?:mt|rb)[sp]_[0-9A-Za-z]{8,}")


class Work:
    """The mark "the SDK works now" of one thread.

    The SDK works while it prepares an event or writes its own log. A capture in
    that time is dropped. Thus a log line of the SDK never becomes an event, and
    a capture never starts another capture.

    The mark also protects the locks of the SDK. The garbage collector and a
    signal can run code of the app on a thread that holds a lock. If that code
    enters the SDK, it must not wait for the same lock. Thus a thread has the mark
    before it takes a lock, and the background thread has it for its full life.

    Only the function that works holds the object, and the thread holds a weak
    reference. So the mark ends with the function in all cases. A flag can stay:
    a RecursionError can stop the code that removes it. Then the SDK is silent
    until the exit.

    The mark is not in a ``ContextVar``, for the reason that ``_collector`` gives.
    The SDK never awaits while it has the mark, so a thread is enough.
    """

    __slots__ = ("__weakref__",)


_marks: Marks[Work] = Marks()


def is_busy() -> bool:
    return _marks.get() is not None


def start_work(work: Work) -> weakref.ref[Work] | None:
    """Sets the mark and returns the old one. The caller keeps ``work`` in a local variable."""
    return _marks.set(work)


def end_work(old: weakref.ref[Work] | None) -> None:
    _marks.restore(old)


# The soft time limit of a Celery task. The Celery integration sets it. A signal handler
# raises it at a random line, also at a line of the SDK. If the SDK keeps it, the task
# runs until its hard limit. An "except" with this tuple needs no call, so it also works
# near the recursion limit.
time_limits: tuple[type[Exception], ...] = ()


class SdkLogger:
    """Logs the problems of the SDK itself.

    Each error message goes out one time for each process, so a broken setup
    does not fill the log. Debug messages go out only when the option
    ``debug`` is true.
    """

    def __init__(self, writer: Callable[[str], None] | None = None, debug: bool = False) -> None:
        self._writer = writer
        self._debug = debug
        # A dict and no lock: dict.setdefault() is one step for all the threads.
        self._seen: dict[str, object] = {}
        self._secrets: tuple[str, ...] = ()
        if debug and writer is None:
            if not _log.handlers:
                handler = logging.StreamHandler(sys.stderr)
                handler.setFormatter(logging.Formatter("%(message)s"))
                _log.addHandler(handler)
            _log.setLevel(logging.DEBUG)

    def hide(self, key: str) -> None:
        """Removes the key from each line. An HTTP library can put it in an error text."""
        if key:
            # An error text often has the repr() of the header.
            forms = {key, repr(key)[1:-1], repr(key.encode("utf-8", "replace"))[2:-1]}
            self._secrets = tuple(sorted(forms, key=len, reverse=True))

    @property
    def debug_enabled(self) -> bool:
        return self._debug

    def error(self, message: str, *, repeat: bool = False) -> None:
        """Logs a problem. With ``repeat``, the same message can go out again."""
        if not repeat:
            mine = object()
            if self._seen.setdefault(message, mine) is not mine:
                return
        self._write(logging.ERROR, message)

    def failure(self, what: str, error: BaseException) -> None:
        """Logs an exception that the SDK caught. The ``str()`` of it can fail."""
        try:
            text = str(error)
        except time_limits:
            raise
        except Exception:
            text = type(error).__name__
        self.error(f"{what} failed: {text}")

    def debug(self, message: str) -> None:
        if self._debug:
            self._write(logging.DEBUG, message)

    def lost(self, cause: str, count: int = 1) -> None:
        """Tells in the debug log why an event did not go out. It has no data of the event."""
        if self._debug:
            events = "1 event" if count == 1 else f"{count} events"
            self.debug(f"The SDK did not send {events}. The cause is {cause}.")

    def _write(self, level: int, message: str) -> None:
        for secret in self._secrets:
            message = message.replace(secret, _FILTERED)
        text = "[mothtrap] " + _KEY_FORM.sub(_FILTERED, message)
        work = Work()
        token = start_work(work)
        try:
            if self._writer is not None:
                self._writer(text)
            else:
                _log.log(level, text)
        except time_limits:
            raise
        except Exception:
            # The logger of the app failed. The SDK never throws into the app.
            pass
        finally:
            end_work(token)

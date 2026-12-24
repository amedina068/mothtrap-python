"""The rules that choose which events the app reports.

A rule runs before the SDK reads the frames and the source lines, so an ignored event
costs almost nothing. A pattern is a text or a compiled ``re.Pattern``:

- For a message, a text means "contains".
- For a transaction and a logger, a text means "equal", with ``*`` as a wildcard. A
  logger also matches with its children.
- For all of them, a compiled pattern uses ``search()``.

A bad pattern gives one log line, and the SDK ignores only that pattern.
"""

from __future__ import annotations

import functools
import re
from collections.abc import Callable, Iterable
from typing import Any

from mothtrap._logger import SdkLogger
from mothtrap.event import normalize_level
from mothtrap.options import Options

Test = Callable[[str], object]

# The SDK reads only the part of a message that the event keeps.
MAX_TEXT = 8192

# Python has one number for CRITICAL and FATAL, so they have one rank here.
_RANKS = {"debug": 0, "info": 1, "warning": 2, "error": 3, "critical": 4, "fatal": 4}


class Rules:
    """The patterns and the lowest level of one client."""

    def __init__(self, options: Options, logger: SdkLogger) -> None:
        self._logger = logger
        self.messages = self._tests("ignore_messages", options.ignore_messages, _contains)
        self.transactions = self._tests(
            "ignore_transactions", options.ignore_transactions, _wildcard
        )
        self.loggers = self._tests("ignore_loggers", options.ignore_loggers, _with_children)
        self.exceptions = self._classes(options.ignore_exceptions)
        self._min_rank = self._rank(options.min_level)
        self.is_active = bool(
            self.messages or self.transactions or self.loggers or self._min_rank is not None
        )
        # Each log line asks for its logger.
        self.ignores_logger = functools.lru_cache(maxsize=1024)(self._ignores_logger)

    def is_too_low(self, level: str) -> bool:
        return self._min_rank is not None and _RANKS.get(level, 3) < self._min_rank

    def ignores_transaction(self, transaction: str) -> bool:
        return _matches(self.transactions, transaction)

    def ignores_message(self, texts: Iterable[str]) -> bool:
        return any(_matches(self.messages, text[:MAX_TEXT]) for text in texts)

    def _ignores_logger(self, name: str) -> bool:
        return _matches(self.loggers, name)

    def _tests(self, option: str, values: Any, make: Callable[[str], Test]) -> tuple[Test, ...]:
        tests: list[Test] = []
        for value in values:
            if isinstance(value, str) and value.strip():
                tests.append(make(value))
            elif isinstance(value, re.Pattern) and isinstance(value.pattern, str):
                tests.append(value.search)
            else:
                # Not the value: a part of it can be private.
                self._logger.error(
                    f"The option {option} has a pattern that is not valid. Its type is "
                    f"{type(value).__name__}. Use a text that is not empty, or a compiled "
                    "pattern for text. The SDK ignores this pattern.",
                    repeat=True,
                )
        return tuple(tests)

    def _classes(self, values: Iterable[Any]) -> tuple[type | str, ...]:
        """The classes and the names of ``ignore_exceptions``. A class can be a mixin."""
        found: list[type | str] = []
        for value in values:
            if isinstance(value, type) or (isinstance(value, str) and value.strip()):
                found.append(value)
            else:
                self._logger.error(
                    f"The option ignore_exceptions has a value that is not valid. Its type is "
                    f"{type(value).__name__}. Use a class or the name of a class. The SDK "
                    "ignores this value.",
                    repeat=True,
                )
        return tuple(found)

    def _rank(self, level: str | int | None) -> int | None:
        if level is None:
            return None
        name = "" if isinstance(level, bool) else normalize_level(level, "")
        if name not in _RANKS:
            self._logger.error(
                "The option min_level is not valid. Use debug, info, warning, error or fatal. "
                "The SDK ignores the option."
            )
            return None
        return _RANKS[name]


def _matches(tests: tuple[Test, ...], text: str) -> bool:
    return any(test(text) for test in tests)


def _contains(part: str) -> Test:
    return lambda text: part in text


def _wildcard(pattern: str, end: str = "") -> Test:
    parts = (re.escape(part) for part in pattern.split("*"))
    return re.compile(".*".join(parts) + end, re.DOTALL).fullmatch


def _with_children(pattern: str) -> Test:
    return _wildcard(pattern, r"(?:\..*)?")

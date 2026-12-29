"""Builds the event of PROTOCOL.md, section 10, from an exception or a message."""

from __future__ import annotations

import builtins
import datetime
import logging
import platform
import re
import sys
from collections.abc import Mapping, Sequence
from typing import Any

from mothtrap import _logger
from mothtrap.options import Options
from mothtrap.scrubber import FILTERED, Scrubber
from mothtrap.serializer import cut, safe_str, serialize, without_arguments
from mothtrap.stacktrace import StacktraceBuilder

MAX_EXCEPTIONS = 10
LEVELS = ("debug", "info", "warning", "error", "critical", "fatal")
_PLACEHOLDER = re.compile(r"\{([A-Za-z0-9_.]+)\}")

_LEVEL_ALIASES = {
    "warn": "warning",
    "err": "error",
    "crit": "critical",
    "emergency": "fatal",
    "alert": "critical",
    "notice": "info",
    "exception": "error",
}


def normalize_level(level: str | int | None, default: str = "error") -> str:
    """Turns a level name or a ``logging`` number into a protocol level."""
    if level is None:
        return default
    if isinstance(level, int):
        return level_from_logging(level)
    name = str(level).strip().lower()
    if name in LEVELS:
        return name
    return _LEVEL_ALIASES.get(name, default)


def level_from_logging(levelno: int) -> str:
    if levelno >= logging.CRITICAL:
        return "critical"
    if levelno >= logging.ERROR:
        return "error"
    if levelno >= logging.WARNING:
        return "warning"
    if levelno >= logging.INFO:
        return "info"
    return "debug"


def format_time(timestamp: float | None = None) -> str:
    """An RFC 3339 time in UTC with milliseconds, for example 2026-12-21T10:00:00.250Z."""
    if timestamp is None:
        moment = datetime.datetime.now(datetime.timezone.utc)
    else:
        moment = datetime.datetime.fromtimestamp(timestamp, datetime.timezone.utc)
    return moment.strftime("%Y-%m-%dT%H:%M:%S.") + f"{moment.microsecond // 1000:03d}Z"


def interpolate(template: str, params: Mapping[str, Any]) -> str:
    """Puts the value of each placeholder such as ``{order}`` into the text."""
    if not params or "{" not in template:
        return template

    def replace(match: re.Match[str]) -> str:
        name = match.group(1)
        return _stringify(params[name]) if name in params else match.group(0)

    return _PLACEHOLDER.sub(replace, template)


def _stringify(value: Any) -> str:
    if value is None:
        return "null"
    if isinstance(value, bool):
        return "true" if value else "false"
    return safe_str(value, 8192)


class EventFactory:
    def __init__(self, options: Options) -> None:
        self.options = options
        self.stacktrace = StacktraceBuilder(options)
        self._scrubber = (
            Scrubber(options.scrub_fields, options.scrub_allow) if options.scrub else None
        )
        self._contexts = {
            "runtime": {
                "name": platform.python_implementation(),
                "version": platform.python_version(),
            },
            "os": {"name": platform.system(), "version": platform.release()},
        }

    def base(self, level: str) -> dict[str, Any]:
        event: dict[str, Any] = {
            "timestamp": format_time(),
            "level": level,
            "platform": "python",
        }
        options = self.options
        if options.server_name:
            event["server_name"] = cut(options.server_name, 256)
        if options.release:
            event["release"] = cut(options.release, 200)
        if options.dist:
            event["dist"] = cut(options.dist, 64)
        if options.environment:
            event["environment"] = cut(options.environment, 64)
        event["contexts"] = {name: dict(value) for name, value in self._contexts.items()}
        return event

    def from_exception(
        self, error: BaseException, mechanism: dict[str, Any], level: str = "error"
    ) -> dict[str, Any]:
        event = self.base(level)
        event["exceptions"] = self.exceptions(error, mechanism)
        return event

    def exceptions(self, error: BaseException, mechanism: dict[str, Any]) -> list[dict[str, Any]]:
        """The exception and its linked exceptions (PROTOCOL.md, section 10).

        The list obeys the rules of protocol 1.3. With more than one
        exception, each item has ``exception_id``, and each linked item has
        ``parent_id`` and ``source``. With one exception, the item has none
        of these fields.
        """
        links = exception_tree(error)
        handled = bool(mechanism.get("handled", True))
        out: list[dict[str, Any]] = []
        for index, (current, source, parent_id) in enumerate(links):
            item: dict[str, Any] = {"type": cut(type(current).__name__, 256)}
            module = type(current).__module__
            if module and module != "builtins":
                item["module"] = cut(module, 256)
            message = exception_message(current)
            if message:
                item["message"] = cut(message, 8192)
            if source is None or parent_id is None:
                found = {
                    key: value
                    for key, value in mechanism.items()
                    if key not in ("source", "exception_id", "parent_id", "is_exception_group")
                }
                if len(links) > 1:
                    found["exception_id"] = 0
            else:
                found = {
                    "type": "chained",
                    "handled": handled,
                    "source": source,
                    "exception_id": index,
                    "parent_id": parent_id,
                }
            if is_exception_group(current):
                found["is_exception_group"] = True
            item["mechanism"] = found
            item["frames"] = self.stacktrace.from_traceback(current.__traceback__)
            out.append(item)
        return out

    def from_message(
        self,
        template: str,
        level: str = "info",
        params: Mapping[str, Any] | Sequence[Any] | None = None,
        formatted: str | None = None,
    ) -> dict[str, Any]:
        """Builds a message event.

        A placeholder such as ``{order}`` takes its value from ``params``,
        and the event keeps the template for the grouping. A placeholder with
        a sensitive name gets ``[Filtered]`` in place of its value.
        """
        message: dict[str, Any] = {}
        if isinstance(params, Mapping):
            named = dict(params)
            if self._scrubber is not None:
                for name, value in params.items():
                    if isinstance(name, str) and self._scrubber.is_secret(name, value):
                        named[name] = FILTERED
            text = interpolate(template, named) if formatted is None else formatted
            used = [named[name] for name in _PLACEHOLDER.findall(template) if name in named]
            message["formatted"] = cut(text, 8192)
            if used:
                message["template"] = cut(template, 8192)
                message["params"] = serialize(used, max_depth=3)
        else:
            message["formatted"] = cut(template if formatted is None else formatted, 8192)
            if params:
                message["template"] = cut(template, 8192)
                message["params"] = serialize(list(params), max_depth=3)
        event = self.base(level)
        event["message"] = message
        if self.options.attach_stacktrace:
            frames = self.stacktrace.from_current_stack()
            if frames:
                event["stacktrace"] = {"frames": frames}
        return event


_BASE_EXCEPTION_GROUP: type[BaseException] | None = getattr(builtins, "BaseExceptionGroup", None)


def is_exception_group(error: BaseException) -> bool:
    """True for a ``BaseExceptionGroup``.

    Python 3.10 has no such class. There, anyio and other packages use the class of the
    package ``exceptiongroup``.
    """
    group = _BASE_EXCEPTION_GROUP
    if group is None:
        group = getattr(sys.modules.get("exceptiongroup"), "BaseExceptionGroup", None)
    return group is not None and isinstance(error, group)


# An exception, its source and the index of its parent.
Link = tuple[BaseException, str | None, int | None]


def exception_tree(error: BaseException) -> list[Link]:
    """Walks the linked exceptions depth first (PROTOCOL.md, section 10).

    The walk adds an exception, then each member of its group in order,
    then its cause. It follows ``__cause__`` first. With no cause, it
    follows ``__context__``, unless ``__suppress_context__`` is true. Each
    item is the exception, its ``source`` and the index of its parent. The
    walk keeps the first 10 exceptions and adds no exception two times.
    """
    out: list[Link] = []
    _visit(error, None, None, out, set())
    return out


def _visit(
    current: BaseException,
    source: str | None,
    parent_id: int | None,
    out: list[Link],
    seen: set[int],
) -> None:
    # Not an inner function: one that calls itself is a cycle. The exception, with the local
    # data of its frames, then stays in memory until the garbage collector runs.
    if len(out) >= MAX_EXCEPTIONS or id(current) in seen:
        return
    seen.add(id(current))
    index = len(out)
    out.append((current, source, parent_id))
    if is_exception_group(current):
        members = getattr(current, "exceptions", ())
        for position, member in enumerate(members):
            if len(out) >= MAX_EXCEPTIONS:
                break
            if isinstance(member, BaseException):
                _visit(member, f"exceptions[{position}]", index, out, seen)
    if current.__cause__ is not None:
        _visit(current.__cause__, "__cause__", index, out, seen)
    elif current.__context__ is not None and not current.__suppress_context__:
        _visit(current.__context__, "__context__", index, out, seen)


def exception_message(error: BaseException) -> str:
    try:
        if isinstance(error, KeyError) and len(error.args) == 1:
            return repr(error.args[0])
        return without_arguments(str(error))
    except _logger.time_limits:
        raise
    except Exception:
        return "<the message of the exception failed to convert to text>"


def record_text(record: logging.LogRecord) -> str:
    """The text of a log record with its arguments."""
    try:
        return without_arguments(record.getMessage())
    except _logger.time_limits:
        raise
    except Exception:
        return safe_str(record.msg)

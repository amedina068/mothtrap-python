"""Builds the event of PROTOCOL.md, section 10, from an exception or a message."""

from __future__ import annotations

import datetime
import logging
import platform
import re
from collections.abc import Mapping, Sequence
from typing import Any

from mothtrap.options import Options
from mothtrap.scrubber import FILTERED, Scrubber
from mothtrap.serializer import cut, safe_str, serialize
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
        self._scrubber = Scrubber(options.scrub_fields) if options.scrub else None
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
        """The exception and its causes, newest first (PROTOCOL.md, section 10).

        The chain follows ``__cause__`` first. With no cause, it follows
        ``__context__``, unless ``__suppress_context__`` is true. The protocol
        has no field for the kind of link, so each cause has it in
        ``mechanism.data.relation``.
        """
        out: list[dict[str, Any]] = []
        seen: set[int] = set()
        current: BaseException | None = error
        relation: str | None = None
        handled = bool(mechanism.get("handled", True))
        while current is not None and len(out) < MAX_EXCEPTIONS and id(current) not in seen:
            seen.add(id(current))
            item: dict[str, Any] = {"type": cut(type(current).__name__, 256)}
            module = type(current).__module__
            if module and module != "builtins":
                item["module"] = cut(module, 256)
            message = _exception_message(current)
            if message:
                item["message"] = cut(message, 8192)
            if relation is None:
                item["mechanism"] = dict(mechanism)
            else:
                item["mechanism"] = {
                    "type": "chained",
                    "handled": handled,
                    "data": {"relation": relation},
                }
            item["frames"] = self.stacktrace.from_traceback(current.__traceback__)
            out.append(item)
            if current.__cause__ is not None:
                current, relation = current.__cause__, "__cause__"
            elif current.__context__ is not None and not current.__suppress_context__:
                current, relation = current.__context__, "__context__"
            else:
                current = None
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
                for name in named:
                    if isinstance(name, str) and self._scrubber.is_sensitive(name):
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


def _exception_message(error: BaseException) -> str:
    try:
        if isinstance(error, KeyError) and len(error.args) == 1:
            return repr(error.args[0])
        return str(error)
    except Exception:
        return "<the message of the exception failed to convert to text>"

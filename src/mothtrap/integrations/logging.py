"""Turns ``logging`` records into breadcrumbs and events.

A record at ``breadcrumb_level`` or higher becomes a breadcrumb. A record at
``event_level`` or higher becomes an event. A record with ``exc_info`` sends
the exception. If the SDK already captured that exception object, the record
sends nothing, so one error does not make two events.

The level of each logger of the app applies first. A record that its logger
drops never reaches the handler.
"""

from __future__ import annotations

import logging
from typing import Any

from mothtrap._logger import LOGGER_NAME
from mothtrap.serializer import cut, safe_str, serialize

_handler: MothtrapHandler | None = None


class MothtrapHandler(logging.Handler):
    """A ``logging`` handler that sends records to Mothtrap.

    Add it to a logger by hand, or let ``mothtrap.init()`` add it to the
    root logger with the options ``logging_breadcrumb_level`` and
    ``logging_event_level``.
    """

    def __init__(
        self,
        *,
        breadcrumb_level: int | None = logging.INFO,
        event_level: int | None = logging.ERROR,
    ) -> None:
        levels = [level for level in (breadcrumb_level, event_level) if level is not None]
        super().__init__(min(levels) if levels else logging.CRITICAL + 1)
        self.breadcrumb_level = breadcrumb_level
        self.event_level = event_level

    def emit(self, record: logging.LogRecord) -> None:
        try:
            if record.name == LOGGER_NAME or record.name.startswith(LOGGER_NAME + "."):
                return
            from mothtrap.api import get_client

            client = get_client()
            if client is None:
                return
            if self.event_level is not None and record.levelno >= self.event_level:
                self._capture(client, record)
            elif self.breadcrumb_level is not None and record.levelno >= self.breadcrumb_level:
                client.add_breadcrumb(
                    _formatted(record),
                    cut(record.name, 64),
                    type="error" if record.levelno >= logging.ERROR else "default",
                    level=record.levelno,
                    timestamp=record.created,
                )
        except Exception:
            # The SDK never throws into the app, also not from a log call.
            pass

    def _capture(self, client: Any, record: logging.LogRecord) -> None:
        fields: dict[str, Any] = {"logger": cut(record.name, 64)}
        template = record.msg if isinstance(record.msg, str) else safe_str(record.msg)
        params = _params(record)
        error = record.exc_info[1] if record.exc_info else None
        if error is not None:
            if client.was_captured(error):
                return
            message: dict[str, Any] = {"formatted": cut(_formatted(record), 8192)}
            if params:
                message["template"] = cut(template, 8192)
                message["params"] = serialize(params, max_depth=3)
            fields["message"] = message
            client.capture_exception(
                error,
                level=record.levelno,
                mechanism={"type": "logging", "handled": True},
                fields=fields,
            )
            return
        client.capture_message(
            template, record.levelno, params or None, formatted=_formatted(record), fields=fields
        )


def _params(record: logging.LogRecord) -> list[Any]:
    args = record.args
    if not args:
        return []
    if isinstance(args, tuple):
        return list(args)
    return [args]


def _formatted(record: logging.LogRecord) -> str:
    try:
        return record.getMessage()
    except Exception:
        return safe_str(record.msg)


def install(breadcrumb_level: int | None, event_level: int | None) -> bool:
    """Adds one handler to the root logger. Returns False when both levels are None."""
    global _handler
    root = logging.getLogger()
    if _handler is not None:
        root.removeHandler(_handler)
        _handler = None
    if breadcrumb_level is None and event_level is None:
        return False
    _handler = MothtrapHandler(breadcrumb_level=breadcrumb_level, event_level=event_level)
    root.addHandler(_handler)
    return True


def uninstall() -> None:
    """Removes the handler that ``install()`` added."""
    install(None, None)

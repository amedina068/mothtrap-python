"""Turns ``logging`` records into breadcrumbs and events.

A record at ``breadcrumb_level`` or higher becomes a breadcrumb. A record at
``event_level`` or higher becomes an event. A record with ``exc_info`` sends
the exception. If the SDK already captured that exception object, the record
sends nothing, so one error does not make two events.

The level of each logger of the app applies first. A record that its logger
drops never reaches the SDK.

``init()`` does not add a handler to the root logger. With a handler on the
root logger, Python ignores a later ``logging.basicConfig()`` and does not
print warnings by default, and Flask adds no handler of its own. Thus the app
loses its logs. In place of a handler, the SDK wraps
``logging.Logger.callHandlers`` and reads each record after the handlers of
the app. A record that does not propagate to the root logger does not reach
the SDK, as for a handler on the root logger.
"""

from __future__ import annotations

import logging
from typing import Any

from mothtrap._logger import LOGGER_NAME, is_busy
from mothtrap.serializer import cut, safe_str, serialize

# The handler that init() connects to all the loggers.
_handler: MothtrapHandler | None = None
# The function that the wrapper calls. It is never None, because another thread
# can be in the wrapper while uninstall() runs.
_call_handlers: Any = logging.Logger.callHandlers
_wrapped = False

# What the SDK already made from a record. The attribute is on the record, so a
# record that reaches two handlers of the SDK does not count two times.
_RESULT = "_mothtrap_result"
_BREADCRUMB = 1
_EVENT = 2


class MothtrapHandler(logging.Handler):
    """A ``logging`` handler that sends records to Mothtrap.

    ``mothtrap.init()`` reads the records of all the loggers that propagate,
    so an app needs this handler only for a logger with other levels or with
    ``propagate = False``.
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

    def handle(self, record: logging.LogRecord) -> bool:
        """Calls ``emit()`` with no lock, so a thread never waits for another one."""
        try:
            found = self.filter(record)
        except Exception:
            return False
        if not found:
            return False
        self.emit(found if isinstance(found, logging.LogRecord) else record)
        return True

    def emit(self, record: logging.LogRecord) -> None:
        try:
            if is_busy() or record.name.split(".", 1)[0] == LOGGER_NAME:
                return
            level = record.levelno
            if self.event_level is not None and level >= self.event_level:
                result = _EVENT
            elif self.breadcrumb_level is not None and level >= self.breadcrumb_level:
                result = _BREADCRUMB
            else:
                return
            if getattr(record, _RESULT, 0) >= result:
                return
            from mothtrap.api import get_client

            client = get_client()
            if client is None:
                return
            setattr(record, _RESULT, result)
            if result == _EVENT:
                self._capture(client, record)
            else:
                client.add_breadcrumb(
                    _formatted(record),
                    cut(record.name, 64),
                    type="error" if level >= logging.ERROR else "default",
                    level=level,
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


def _reaches_root(logger: Any) -> bool:
    while logger is not None and logger.parent is not None:
        if not logger.propagate:
            return False
        logger = logger.parent
    return True


def _wrapper(self: logging.Logger, record: logging.LogRecord) -> None:
    """Replaces ``logging.Logger.callHandlers``. The handlers of the app run first."""
    try:
        _call_handlers(self, record)
    finally:
        handler = _handler
        if handler is not None and record.levelno >= handler.level:
            try:
                if _reaches_root(self):
                    handler.handle(record)
            except Exception:
                pass


def install(breadcrumb_level: int | None, event_level: int | None) -> bool:
    """Reads the records of all the loggers. Returns False when both levels are None."""
    global _handler, _call_handlers, _wrapped
    if breadcrumb_level is None and event_level is None:
        uninstall()
        return False
    _handler = MothtrapHandler(breadcrumb_level=breadcrumb_level, event_level=event_level)
    if not _wrapped:
        _wrapped = True
        _call_handlers = logging.Logger.callHandlers
        logging.Logger.callHandlers = _wrapper  # type: ignore[method-assign]
    return True


def uninstall() -> None:
    """Stops the read of the records, and puts back the function of ``logging``.

    If other code wrapped the function after the SDK, the wrapper stays and only
    calls the function of ``logging``.
    """
    global _handler, _wrapped
    _handler = None
    if logging.Logger.callHandlers is _wrapper:
        logging.Logger.callHandlers = _call_handlers  # type: ignore[method-assign]
        _wrapped = False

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

import functools
import logging
import sys
from typing import Any

from mothtrap import _logger
from mothtrap._logger import LOGGER_NAME, is_busy
from mothtrap.event import record_text
from mothtrap.scope import Scope
from mothtrap.serializer import cut, in_budget, safe_str, serialize

# The handler that init() connects to all the loggers.
_handler: MothtrapHandler | None = None
# The function that the wrapper calls. It is never None, because another thread
# can be in the wrapper while uninstall() runs.
_call_handlers: Any = logging.Logger.callHandlers
_wrapped = False
# True when a failed asyncio task that nobody awaits makes an event.
_task_errors = False

# What the SDK already made from a record. The attribute is on the record, so a
# record that reaches two handlers of the SDK does not count two times.
_RESULT = "_mothtrap_result"
_BREADCRUMB = 1
_EVENT = 2


def _level_number(level: int | str | None, default: int) -> int | None:
    """Reads a level name. A log configuration in YAML or JSON has only names."""
    if level is None or isinstance(level, int):
        return level
    name = str(level).strip()
    found = int(name) if name.isdecimal() else logging.getLevelName(name.upper())
    if isinstance(found, int):
        return found
    from mothtrap.api import get_client

    text = (
        f"The level {cut(name, 64)!r} is not valid. Use a level of the module logging, "
        f"for example ERROR. The SDK uses {logging.getLevelName(default)}."
    )
    client = get_client()
    if client is None:
        logging.getLogger(LOGGER_NAME).error("[mothtrap] %s", text)
    else:
        client.logger.error(text)
    return default


class MothtrapHandler(logging.Handler):
    """A ``logging`` handler that sends records to Mothtrap.

    ``mothtrap.init()`` reads the records of all the loggers that propagate,
    so an app needs this handler only for a logger with other levels or with
    ``propagate = False``.
    """

    def __init__(
        self,
        *,
        breadcrumb_level: int | str | None = logging.INFO,
        event_level: int | str | None = logging.ERROR,
    ) -> None:
        self.breadcrumb_level = _level_number(breadcrumb_level, logging.INFO)
        self.event_level = _level_number(event_level, logging.ERROR)
        levels = [level for level in (self.breadcrumb_level, self.event_level) if level is not None]
        super().__init__(min(levels) if levels else logging.CRITICAL + 1)

    def handle(self, record: logging.LogRecord) -> bool:
        """Calls ``emit()`` with no lock, so a thread never waits for another one."""
        try:
            found = self.filter(record)
        except _logger.time_limits:
            raise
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
            if _has_job_arguments(record):
                return
            level = record.levelno
            if (_task_errors and _is_task_failure(record)) or (
                self.event_level is not None
                and level >= self.event_level
                and not _is_django_client_error(record)
                and not _is_celery_failure(record)
            ):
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
            if client.rules.loggers and client.rules.ignores_logger(record.name):
                error = _error(record)
                # A framework logs the exception after the SDK captured it.
                if result == _EVENT and not (error is not None and client.was_captured(error)):
                    client.logger.lost("the option ignore_loggers")
                return
            setattr(record, _RESULT, result)
            if result == _EVENT:
                self._capture(client, record)
            else:
                client.add_breadcrumb(
                    record_text(record),
                    cut(record.name, 64),
                    type="error" if level >= logging.ERROR else "default",
                    level=level,
                    timestamp=record.created,
                )
        except _logger.time_limits:
            raise
        except Exception:
            # The SDK never throws into the app, also not from a log call.
            pass

    def _capture(self, client: Any, record: logging.LogRecord) -> None:
        """Gives the client a function that builds the message.

        The client calls it only when it keeps the event. Thus a log call in an
        outage pause does not format the record.
        """
        error = _error(record)
        fields = functools.partial(_fields, record)
        if error is None:
            fields = functools.partial(_message_fields, client, record)
            client.capture_message("", record.levelno, fields=fields, record=record)
        elif _task_errors and _is_task_failure(record):
            # Python logs it when it removes the task. This can occur in another request,
            # so the event does not get the data of the current scope.
            client.capture_exception(
                error,
                level=record.levelno,
                mechanism={"type": "asyncio", "handled": False},
                fields=fields,
                record=record,
                scope=Scope(),
            )
        elif not client.was_captured(error):
            client.capture_exception(
                error,
                level=record.levelno,
                mechanism={"type": "logging", "handled": True},
                fields=fields,
                record=record,
            )


def _error(record: logging.LogRecord) -> BaseException | None:
    return record.exc_info[1] if record.exc_info else None


def _is_task_failure(record: logging.LogRecord) -> bool:
    """True for the line about an asyncio task that failed and that no code awaited.

    The SDK reads this line, and does not touch the exception handler of the loop. If the
    app has its own handler, Python writes no line and the app decides what to do.
    """
    return (
        record.name == "asyncio"
        and isinstance(record.msg, str)
        and record.msg.startswith("Task exception was never retrieved")
        and _error(record) is not None
    )


def _is_django_client_error(record: logging.LogRecord) -> bool:
    """True for a record of Django about an answer 400, 403 or 404.

    Django logs each ``SuspiciousOperation`` as an error on ``django.security.*``.
    The Django integration does not send these exceptions. A record of a logger
    of the app is not from Django, so it stays an event.
    """
    error = _error(record)
    if error is None or record.name.split(".", 1)[0] != "django":
        return False
    # The module is there only when the app uses the integration.
    integration = sys.modules.get("mothtrap.integrations.django")
    return integration is not None and bool(integration.is_client_error(error))


def _is_celery_failure(record: logging.LogRecord) -> bool:
    """True for a line of Celery about a failed task. The Celery integration sends it."""
    integration = sys.modules.get("mothtrap.integrations.celery")
    return integration is not None and bool(integration.is_failure_record(record))


def _has_job_arguments(record: logging.LogRecord) -> bool:
    """True for a line of RQ that has the arguments of a job. They never go out."""
    integration = sys.modules.get("mothtrap.integrations.rq")
    return integration is not None and bool(integration.is_private_record(record))


def _fields(record: logging.LogRecord) -> dict[str, Any]:
    """The fields that the event gets from the record. It runs in the repr() budget."""
    message: dict[str, Any] = {"formatted": cut(in_budget(record_text, record), 8192)}
    params = _params(record)
    if params:
        template = record.msg if isinstance(record.msg, str) else in_budget(safe_str, record.msg)
        message["template"] = cut(template, 8192)
        message["params"] = serialize(params, max_depth=3)
    return {"logger": cut(record.name, 64), "message": message}


def _message_fields(client: Any, record: logging.LogRecord) -> dict[str, Any]:
    """The fields of a record with no exception. The frame tells the place of the log call."""
    fields = _fields(record)
    if not client.options.attach_stacktrace:
        frames = client.events.stacktrace.from_record(record)
        if frames:
            fields["stacktrace"] = {"frames": frames}
    return fields


def _params(record: logging.LogRecord) -> list[Any]:
    args = record.args
    if not args:
        return []
    if isinstance(args, tuple):
        return list(args)
    return [args]


def _reaches_root(logger: Any) -> bool:
    while logger is not None and logger.parent is not None:
        if not logger.propagate:
            integration = sys.modules.get("mothtrap.integrations.celery")
            return integration is not None and bool(integration.is_task_logger(logger.name))
        logger = logger.parent
    # A logger that the app made by hand has no parent and is not the root logger.
    return logger is logging.root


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
            except _logger.time_limits:
                raise
            except Exception:
                pass


# An app can walk the stack to find the caller of a log line, as the recipe of
# loguru does. It skips the frames of the module logging by their file name. With
# its own file name, the wrapper is the source of each log line of the app.
_wrapper.__code__ = _wrapper.__code__.replace(co_filename=logging.__file__)


def install(
    breadcrumb_level: int | str | None, event_level: int | str | None, task_errors: bool = False
) -> bool:
    """Reads the records of all the loggers. Returns False when both levels are None."""
    global _handler, _call_handlers, _wrapped, _task_errors
    is_on = breadcrumb_level is not None or event_level is not None
    if not is_on and not task_errors:
        uninstall()
        return False
    _task_errors = task_errors
    _handler = MothtrapHandler(breadcrumb_level=breadcrumb_level, event_level=event_level)
    if task_errors:
        _handler.setLevel(min(_handler.level, logging.ERROR))
    if not _wrapped:
        _wrapped = True
        _call_handlers = logging.Logger.callHandlers
        logging.Logger.callHandlers = _wrapper  # type: ignore[method-assign]
    return is_on


def uninstall() -> None:
    """Stops the read of the records, and puts back the function of ``logging``.

    If other code wrapped the function after the SDK, the wrapper stays and only
    calls the function of ``logging``.
    """
    global _handler, _wrapped, _task_errors
    _handler = None
    _task_errors = False
    if logging.Logger.callHandlers is _wrapper:
        logging.Logger.callHandlers = _call_handlers  # type: ignore[method-assign]
        _wrapped = False

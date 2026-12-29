"""The client captures events and gives them to the background worker.

Each public method catches its own errors: the SDK never throws into the app.
"""

from __future__ import annotations

import decimal
import json
import logging
import random
import sys
import uuid
from collections.abc import Callable, Iterable, Iterator, Mapping, Sequence
from contextlib import nullcontext
from typing import Any
from urllib.parse import unquote

from mothtrap import _logger
from mothtrap._app_data import (
    CAPTURED_MARKER,
    SAFE_FIELDS,
    USER_LIMITS,
    attributes,
    exception_fields,
    exception_notes,
    own_user_fields,
    record_extra,
    user_text,
)
from mothtrap._logger import SdkLogger, Work, end_work, is_busy, start_work
from mothtrap._request import RequestInfo, trace_from
from mothtrap._rules import Rules
from mothtrap._version import PACKAGE_NAME, SDK_NAME, VERSION
from mothtrap.event import (
    MAX_EXCEPTIONS,
    EventFactory,
    exception_message,
    exception_tree,
    format_time,
    interpolate,
    normalize_level,
    record_text,
)
from mothtrap.options import Options, is_header_safe, key_problem, url_problem
from mothtrap.scope import (
    MAX_BREADCRUMBS,
    Scope,
    get_global_scope,
    read_scope,
    sequence,
    writable_scope,
)
from mothtrap.scrubber import Scrubber
from mothtrap.serializer import (
    MAX_DEPTH,
    MAX_KEYS,
    cut,
    cut_body,
    in_budget,
    repr_budget,
    safe_str,
    serialize,
    type_name_of,
)
from mothtrap.stacktrace import limit_frames
from mothtrap.transport import BackgroundWorker, HttpTransport, SendState, Transport

MAX_EVENT_BYTES = 1024 * 1024
# An object with this number of characters as JSON can use much of the limit of the scrubber.
_LARGE = 10_000
MAX_MESSAGE = 8192
# The longest search in a chain of exceptions.
MAX_CAUSES = 50
# The types of a user id, in addition to str and int.
_ID_TYPES = (uuid.UUID, decimal.Decimal)
# The budget of the data that the SDK finds itself, for each part of the event.
MAX_ADDED_NODES = 500
BREADCRUMB_TYPES = ("default", "http", "navigation", "query", "error", "user", "debug")

_NO_BUDGET = nullcontext()

# The option for each field of a user that the SDK finds itself. It always sends the id.
_FOUND_USER_OPTIONS = {
    "email": "send_user_email",
    "username": "send_user_name",
    "name": "send_user_name",
}

Event = dict[str, Any]
Hint = dict[str, Any]
EventProcessor = Callable[[Event, Hint], "Event | None"]
Fields = Mapping[str, Any] | Callable[[], Mapping[str, Any]]


class _Mark(int):
    """The mark on a captured exception object: its place in ``scope.sequence``."""

    def __reduce__(self) -> tuple[Any, ...]:
        # An exception that goes to another process loses its mark. The plain 0 needs
        # no import of the SDK there.
        return int, ()


class Client:
    """Captures events and sends them in batches from a background thread."""

    def __init__(self, options: Options) -> None:
        self.options = options
        self.logger = SdkLogger(options.logger, options.debug)
        for name in options.deprecated_env:
            new_name = "MOTHTRAP_" + name.removeprefix("RUSTYBAR_")
            self.logger.error(f"{name} is deprecated. Rename it to {new_name}.")
        for problem in options.problems:
            self.logger.error(problem, repeat=True)
        # Internal. Only the integrations use it.
        self.rules = Rules(options, self.logger)
        self._tags = self._read_tags(options.tags)
        self.events = EventFactory(options)
        self.scrubber = Scrubber(options.scrub_fields, options.scrub_allow)
        self._user_scrubber = self.scrubber.for_user()
        self._integrations: list[str] = list(options.integrations)
        self._processors: list[EventProcessor] = []
        self._last_event_id: str | None = None
        self.state: SendState | None = None
        # Why the SDK has no transport, for the debug log.
        self._off_cause = "that the option enabled is false"
        self.transport = self._make_transport()
        self._worker: BackgroundWorker | None = None
        if self.transport is not None:
            self._worker = BackgroundWorker(
                self.transport,
                self.sdk,
                self.logger,
                options.max_queue_size,
                options.max_queue_bytes,
                self.state,
            )

    def __repr__(self) -> str:
        return f"Client(url={self.options.url!r}, enabled={self.is_enabled()})"

    def is_enabled(self) -> bool:
        return self.options.enabled and self._worker is not None

    @property
    def last_event_id(self) -> str | None:
        return self._last_event_id

    @property
    def integration_names(self) -> tuple[str, ...]:
        return tuple(self._integrations)

    def add_integration(self, name: str) -> None:
        """Names an active integration in ``sdk.integrations``."""
        if name not in self._integrations:
            self._integrations.append(name)

    def add_event_processor(self, processor: EventProcessor) -> None:
        """Adds a function that can change or drop each event before before_send."""
        self._processors.append(processor)

    def sdk(self) -> dict[str, Any]:
        sdk: dict[str, Any] = {
            "name": self.options.sdk_name or SDK_NAME,
            "version": VERSION,
            "packages": [{"name": PACKAGE_NAME, "version": VERSION}],
        }
        if self._integrations:
            sdk["integrations"] = list(self._integrations)
        return sdk

    def capture_exception(
        self,
        error: BaseException | None = None,
        *,
        level: str | int | None = None,
        mechanism: Mapping[str, Any] | None = None,
        fields: Fields | None = None,
        record: logging.LogRecord | None = None,
        scope: Scope | None = None,
    ) -> str | None:
        """Captures an exception. Returns the event id, or None.

        With no exception, it captures the exception that the current
        ``except`` block handles. A second capture of the same exception
        object does nothing, unless a new request started after the first one.
        ``fields`` can be a function: the client calls it only
        when it builds the event.

        ``record`` and ``scope`` are internal. They are the log record that has the
        exception, and the scope that replaces the current scope for this event.
        """
        try:
            if error is None:
                error = sys.exc_info()[1]
                if error is None:
                    return None
            if _mark_of(error, scope) is not None:
                return None
            found = error

            def texts() -> Iterator[str]:
                yield exception_message(found)
                if record is not None:
                    yield record_text(record)

            def refusal() -> str | None:
                name = normalize_level(level, "error")
                return self._refusal(name, texts, error=found, record=record, scope=scope)

            return self._capture(
                refusal,
                self._exception_event,
                error,
                level,
                mechanism,
                fields,
                record,
                marked=error,
                scope=scope,
            )
        except _logger.time_limits:
            raise
        except Exception as failure:
            # Near the recursion limit, also the logger can fail.
            try:
                self.logger.failure("capture_exception", failure)
            except _logger.time_limits:
                raise
            except Exception:
                pass
            return None

    def was_captured(self, error: BaseException) -> bool:
        """True when the SDK already captured this exception object."""
        return _mark_of(error) is not None

    def was_cause_captured(self, error: BaseException) -> bool:
        """True when the SDK captured an exception that caused this one, in this request."""
        waiting, seen = [error], {id(error)}
        try:
            while waiting and len(seen) <= MAX_CAUSES:
                item = waiting.pop()
                for cause in (item.__cause__, item.__context__):
                    if cause is not None and id(cause) not in seen:
                        if self.was_captured(cause):
                            return True
                        seen.add(id(cause))
                        waiting.append(cause)
        except _logger.time_limits:
            raise
        except Exception:
            pass  # The class of the exception can fail here.
        return False

    def capture_message(
        self,
        message: str,
        level: str | int = "info",
        params: Mapping[str, Any] | Sequence[Any] | None = None,
        *,
        formatted: str | None = None,
        fields: Fields | None = None,
        record: logging.LogRecord | None = None,
    ) -> str | None:
        """Captures a message.

        A placeholder such as ``{order}`` takes its value from ``params``,
        and the event keeps the template for the grouping.
        """

        def texts() -> Iterator[str]:
            if record is not None:
                yield record_text(record)
                if isinstance(record.msg, str):
                    yield record.msg
                return
            yield safe_str(message, MAX_EVENT_BYTES)
            if formatted is not None:
                yield formatted
            elif isinstance(params, Mapping):
                yield interpolate(safe_str(message, MAX_EVENT_BYTES), params)

        def refusal() -> str | None:
            return self._refusal(normalize_level(level, "info"), texts, record=record)

        try:
            return self._capture(
                refusal, self._message_event, message, level, params, formatted, fields, record
            )
        except _logger.time_limits:
            raise
        except Exception as failure:
            try:
                self.logger.failure("capture_message", failure)
            except _logger.time_limits:
                raise
            except Exception:
                pass
            return None

    def capture_event(self, event: Event, hint: Hint | None = None) -> str | None:
        """Captures an event in the shape of PROTOCOL.md, section 10."""

        def refusal() -> str | None:
            level = event.get("level")
            return self._refusal(
                normalize_level(level if isinstance(level, (str, int)) else None, "error"),
                lambda: _event_texts(event),
                transaction=event.get("transaction"),
                logger=event.get("logger"),
            )

        try:
            return self._capture(refusal, lambda: (_cut_event(event), hint or {}))
        except _logger.time_limits:
            raise
        except Exception as failure:
            try:
                self.logger.failure("capture_event", failure)
            except _logger.time_limits:
                raise
            except Exception:
                pass
            return None

    def _capture(
        self,
        refusal: Callable[[], str | None],
        build: Callable[..., tuple[Event, Hint]],
        *args: Any,
        marked: BaseException | None = None,
        scope: Scope | None = None,
    ) -> str | None:
        """Builds an event and gives it to the worker.

        The cheap checks come first. When the SDK drops the event in any case
        (the rules of the app, an outage pause, a rate limit, a full queue, the
        sample rate), the app does not pay for the frames and the scrub.

        ``refusal`` returns the rule of the app that ignores the event, or None.
        ``marked`` is the exception that gets the mark. The mark comes before the sample
        rate, so that a later capture of this object does not get one more chance. If no
        event comes out, for example because ``before_send`` dropped it, the mark goes away.
        """
        if is_busy():
            return None
        work = Work()
        token = start_work(work)
        try:
            if not self.options.enabled:
                self.logger.lost("that the option enabled is false")
                return None
            worker = self._worker
            if worker is None:
                self.logger.lost(self._off_cause)
                return None
            with repr_budget() if self.rules.messages else _NO_BUDGET:
                try:
                    cause = refusal()
                except _logger.time_limits:
                    raise
                except Exception as failure:
                    # A rule that fails ignores nothing. The text can have private data.
                    self.logger.error(f"An ignore rule raised {type(failure).__name__}.")
                    cause = None
                if cause is not None:
                    self.logger.lost(cause)
                    return None
                if marked is not None:
                    attributes(marked)[CAPTURED_MARKER] = _Mark(next(sequence))
                rate = self.options.sample_rate
                if rate < 1.0 and random.random() >= rate:
                    self.logger.lost("the option sample_rate")
                    return None
                if self._blocked():
                    worker.count_unsent()
                    return None
                if worker.is_full():
                    worker.refuse("event")
                    return None
                prepared = None
                try:
                    with repr_budget():
                        prepared = self._prepare(*build(*args), scope)
                finally:
                    if prepared is None and marked is not None:
                        attributes(marked).pop(CAPTURED_MARKER, None)
            if prepared is None:
                return None
            data, size = prepared
            event_id = str(uuid.uuid4())
            if not worker.submit({"type": "event", "id": event_id, "data": data}, size):
                return None
            self._last_event_id = event_id
            return event_id
        finally:
            end_work(token)

    def _exception_event(
        self,
        error: BaseException,
        level: str | int | None,
        mechanism: Mapping[str, Any] | None,
        fields: Fields | None,
        record: logging.LogRecord | None,
    ) -> tuple[Event, Hint]:
        more = _read_fields(fields)
        found = dict(mechanism or {})
        found.setdefault("type", "generic")
        found.setdefault("handled", True)
        event = self.events.from_exception(error, found, normalize_level(level, "error"))
        event.update(more)
        hint: Hint = {"exception": error}
        if record is not None:
            hint["log_record"] = record
        return event, hint

    def _message_event(
        self,
        message: str,
        level: str | int,
        params: Mapping[str, Any] | Sequence[Any] | None,
        formatted: str | None,
        fields: Fields | None,
        record: logging.LogRecord | None,
    ) -> tuple[Event, Hint]:
        more = _read_fields(fields)
        text = message if isinstance(message, str) else safe_str(message, MAX_EVENT_BYTES)
        event = self.events.from_message(text, normalize_level(level, "info"), params, formatted)
        event.update(more)
        return event, {} if record is None else {"log_record": record}

    def add_breadcrumb(
        self,
        message: str | None = None,
        category: str | None = None,
        *,
        type: str = "default",
        level: str | int = "info",
        data: Mapping[str, Any] | None = None,
        timestamp: float | None = None,
        hint: Hint | None = None,
    ) -> None:
        """Adds a breadcrumb to the scope of the current context."""
        try:
            if not self.options.enabled or self.options.max_breadcrumbs == 0:
                return
            crumb: dict[str, Any] = {
                "timestamp": format_time(timestamp),
                "type": type if type in BREADCRUMB_TYPES else "default",
                "level": normalize_level(level, "info"),
            }
            if category:
                crumb["category"] = cut(str(category), 64)
            if message is not None:
                crumb["message"] = cut(str(message), 8192)
            if data:
                # The scope keeps a copy, not the live objects.
                copy = serialize(dict(data), max_depth=3)
                crumb["data"] = copy if isinstance(copy, dict) else {"value": copy}
            before = self.options.before_breadcrumb
            if before is not None:
                try:
                    changed = before(crumb, hint or {})
                except _logger.time_limits:
                    raise
                except Exception as failure:
                    self._hook_failure("before_breadcrumb", failure, "breadcrumb")
                    return
                if changed is None:
                    return
                crumb = changed
            writable_scope().add_breadcrumb(crumb)
        except _logger.time_limits:
            raise
        except Exception as failure:
            try:
                self.logger.failure("add_breadcrumb", failure)
            except _logger.time_limits:
                raise
            except Exception:
                pass

    def flush(self, timeout: float = 2.0) -> bool:
        """Sends the queued events now. Returns False when the time is over."""
        try:
            return True if self._worker is None else self._worker.flush(timeout)
        except _logger.time_limits:
            raise
        except Exception as failure:
            try:
                self.logger.failure("flush", failure)
            except _logger.time_limits:
                raise
            except Exception:
                pass
            return False

    @property
    def has_unsent(self) -> bool:
        return self._worker is not None and self._worker.has_unsent

    @property
    def is_paused(self) -> bool:
        """True in an outage pause, when the SDK sends nothing."""
        return self._worker is not None and self._worker.is_paused

    def send_at_once(self) -> None:
        """Sends each event with no wait for a batch. A signal can end this process."""
        if self._worker is not None:
            self._worker.sends_at_once = True

    def flush_before_exit(self, timeout: float | None = None) -> bool:
        """Sends the queued events when a server stops, for up to ``shutdown_timeout``.

        The process can end with a signal after that. Then Python calls no exit handler,
        so a loss gives its log line here.
        """
        try:
            worker = self._worker
            limit = self.options.shutdown_timeout if timeout is None else timeout
            if worker is not None and not worker.flush_before_exit(limit):
                worker.report_unsent()
                return False
        except _logger.time_limits:
            raise
        except Exception as failure:
            self.logger.failure("flush", failure)
        return True

    def finish_child(self) -> None:
        """``close()`` for a child process of ``multiprocessing``, but the client stays open.

        On Python 3.12 and earlier, the threads of the child can still run after this call.
        Their events go out at once, because no code can wait for them later.
        """
        worker = self._worker
        if worker is None:
            return
        try:
            worker.sends_at_once = True
            if worker.has_unsent:
                self.flush_before_exit()
                if worker.pending == 0:
                    worker.report_unsent()
        except _logger.time_limits:
            raise
        except Exception as failure:
            self.logger.failure("flush", failure)

    def close(self, timeout: float | None = None) -> bool:
        """Sends the queued events, then stops the client."""
        try:
            if self._worker is None:
                return True
            wait = self.options.shutdown_timeout if timeout is None else timeout
            return self._worker.close(wait)
        except _logger.time_limits:
            raise
        except Exception as failure:
            try:
                self.logger.failure("close", failure)
            except _logger.time_limits:
                raise
            except Exception:
                pass
            return False

    def join(self, timeout: float) -> bool:
        """Waits for the last sends of a closed client."""
        return True if self._worker is None else self._worker.join(timeout)

    def _blocked(self) -> bool:
        state = self.state
        if state is None:
            return False
        if state.is_paused():
            cause = "an outage pause"
        elif state.disabled_reason() is not None:
            cause = state.refusal_cause()
        elif state.is_blocked("event"):
            cause = "a rate limit"
        else:
            return False
        state.count_dropped("event")
        self.logger.lost(cause)
        return True

    def _refusal(
        self,
        level: str,
        texts: Callable[[], Iterable[str]],
        *,
        error: BaseException | None = None,
        record: logging.LogRecord | None = None,
        transaction: Any = None,
        logger: Any = None,
        scope: Scope | None = None,
    ) -> str | None:
        """The rule of the app that ignores the event, or None. The cheap rules come first."""
        rules = self.rules
        if rules.is_active:
            scope, base = scope or read_scope(), get_global_scope()
            wanted = scope.level or base.level
            if rules.is_too_low(normalize_level(wanted, level) if wanted else level):
                return "the option min_level"
            name = record.name if record is not None else logger
            if rules.loggers and isinstance(name, str) and rules.ignores_logger(name):
                return "the option ignore_loggers"
        if error is not None and self._ignored(error):
            return "the option ignore_exceptions"
        if rules.transactions:
            found = transaction or self._transaction(scope or read_scope(), get_global_scope())
            if isinstance(found, str) and rules.ignores_transaction(found):
                return "the option ignore_transactions"
        if rules.messages and rules.ignores_message(texts()):
            return "the option ignore_messages"
        return None

    def _transaction(self, current: Scope, base: Scope) -> str | None:
        if current.transaction:
            return current.transaction
        if current.transaction_factory is not None and not current.is_request_over():
            try:
                found = current.transaction_factory()
                if found:
                    return found
            except _logger.time_limits:
                raise
            except Exception:
                pass  # The route of a framework can have another shape.
        return base.transaction

    def _read_tags(self, tags: Any) -> dict[str, str]:
        """The option ``tags``. A value that fails becomes the name of its type."""
        if not isinstance(tags, Mapping):
            self.logger.error("The option tags must be a dict. The SDK ignores the option.")
            return {}
        scope = Scope()
        for key, value in tags.items():
            scope.set_tag(str(key), value if isinstance(value, bool) else safe_str(value, 200))
        return scope.tags

    def _ignored(self, error: BaseException) -> bool:
        names: set[str] | None = None
        for rule in self.rules.exceptions:
            if isinstance(rule, type):
                if isinstance(error, rule):
                    return True
                continue
            if names is None:
                names = set()
                for cls in type(error).__mro__:
                    names.add(cls.__name__)
                    names.add(f"{cls.__module__}.{cls.__qualname__}")
            if rule in names:
                return True
        return False

    def _hook_failure(self, hook: str, error: Exception, what: str) -> None:
        """Logs a hook that raised. The hook can be the code that removes private data.

        Thus the caller drops the data. The line has no text of the exception,
        because this text can have the same private data.
        """
        self.logger.error(
            f"{hook} raised {type(error).__name__}. The SDK dropped the {what}.",
            repeat=self.logger.debug_enabled,
        )

    def _prepare(
        self, event: Event, hint: Hint, scope: Scope | None = None
    ) -> tuple[Event, int] | None:
        event = self._apply_scopes(event, get_global_scope(), scope or read_scope())
        for processor in self._processors:
            try:
                changed = processor(event, hint)
            except _logger.time_limits:
                raise
            except Exception as failure:
                self._hook_failure("An event processor", failure, "event")
                return None
            if changed is None:
                self.logger.lost("an event processor")
                return None
            event = changed
        source = event.get("user")
        event = self._build_user(event)
        event = self._apply_budget(event)
        added = self._add_found_data(event, hint, source)
        if self.options.scrub:
            event = self._scrub(event)
        before = self.options.before_send
        if before is not None:
            try:
                changed = before(event, hint)
            except _logger.time_limits:
                raise
            except Exception as failure:
                self._hook_failure("before_send", failure, "event")
                return None
            if changed is None:
                self.logger.lost("the option before_send")
                return None
            event = self._apply_budget(changed)
        return self._fit_size(event, added)

    def _add_found_data(self, event: Event, hint: Hint, user: Any) -> dict[str, list[str]]:
        """Adds the data that the SDK finds itself: on the exception, the log record and the user.

        The data that the app set comes first. It already used its budget of time and of
        values, and it keeps its names. Returns the new names, so that ``_fit_size()`` can
        remove this data before the data of the app.
        """
        error, record = hint.get("exception"), hint.get("log_record")
        added: dict[str, list[str]] = {"contexts": [], "extra": [], "user": []}
        contexts = event.get("contexts", {})
        if isinstance(error, BaseException) and "exception" not in contexts:
            properties = exception_fields(error, self.options.send_exception_properties)
            if properties:
                _add_values(contexts, {"exception": properties}, added["contexts"])
                event["contexts"] = contexts
        found: dict[str, Any] = {}
        if isinstance(error, BaseException):
            if record is not None:
                message = event.get("message")
                found["log_message"] = message.get("formatted") if isinstance(message, dict) else ""
            notes = exception_notes(link[0] for link in exception_tree(error))
            if notes:
                found["notes"] = notes
        extra = event.get("extra", {})
        _add_values(extra, found, added["extra"], "exception_")
        if record is not None:
            _add_values(extra, record_extra(record), added["extra"], "log_")
        if extra:
            event["extra"] = extra
        if isinstance(user, dict):
            moved = own_user_fields(user)
            if not self.options.scrub:
                # Only ``data`` goes out as it is. The other fields never have a credential.
                moved = self.scrubber.for_event().for_user().scrub_deep(moved)
            if moved:
                kept = event.setdefault("user", {})
                _add_values(kept.setdefault("data", {}), moved, added["user"])
        return added

    def _apply_scopes(self, event: Event, base: Scope, current: Scope) -> Event:
        user, user_removed = current.user, current.user_removed
        if user is None and not user_removed:
            # A child task or a thread of the same request can have the user.
            user, user_removed = current.find_shared_user()
            if user is None and not user_removed:
                user = base.user
        if user is not None and "user" not in event:
            event["user"] = dict(user)
        for name in ("tags", "extra"):
            merged = {**getattr(base, name), **getattr(current, name)}
            own = event.get(name)
            if isinstance(own, dict):
                merged.update(own)
            if name == "tags":
                # The option comes last, because an event has a maximum number of tags.
                for key, value in self._tags.items():
                    merged.setdefault(key, value)
            if merged:
                event[name] = merged
        own_contexts = event.get("contexts")
        contexts = {
            **(own_contexts if isinstance(own_contexts, dict) else {}),
            **base.contexts,
            **current.contexts,
        }
        if contexts:
            event["contexts"] = contexts
        fingerprint = current.fingerprint or base.fingerprint
        if fingerprint and "fingerprint" not in event:
            event["fingerprint"] = list(fingerprint)
        level = current.level or base.level
        if level:
            event["level"] = normalize_level(level, str(event.get("level", "error")))
        if "transaction" not in event:
            transaction = self._transaction(current, base)
            if transaction:
                event["transaction"] = transaction
        crumbs = [*base.breadcrumbs, *current.breadcrumbs]
        if crumbs and self.options.max_breadcrumbs > 0:
            own_crumbs = event.get("breadcrumbs")
            existing = own_crumbs if isinstance(own_crumbs, list) else []
            event["breadcrumbs"] = [*crumbs, *existing][-self.options.max_breadcrumbs :]
        factory = current.request_factory or base.request_factory
        if current.is_request_over():
            factory = None
        if factory is not None and "request" not in event:
            self._add_request(event, factory, user_removed)
        return event

    def _add_request(
        self, event: Event, factory: Callable[[], RequestInfo | None], user_removed: bool
    ) -> None:
        try:
            info = factory()
        except _logger.time_limits:
            raise
        except Exception as failure:
            self.logger.failure("The read of the request", failure)
            return
        if info is None:
            return
        event["request"] = info.request
        given = event.get("user")
        user = given if isinstance(given, dict) else {}
        if info.user and not isinstance(given, dict) and not user_removed:
            # The SDK found this user, and the app did not choose its fields.
            user = {
                name: value
                for name, value in info.user.items()
                if (name == "id" and self._is_plain_id(value))
                or getattr(self.options, _FOUND_USER_OPTIONS.get(name, ""), False)
            }
        if info.ip and self.options.send_user_ip and not user.get("ip_address"):
            user = {**user, "ip_address": info.ip}
        if user:
            event["user"] = user
        trace = trace_from(info.traceparent)
        if trace and "trace" not in event:
            event["trace"] = trace

    def _is_plain_id(self, value: Any) -> bool:
        """False for a found id that is an email address or a secret. The app did not choose it."""
        if not issubclass(type(value), str):
            return True
        text = str(value)
        if self.options.send_user_email:
            return self._user_scrubber.scrub_id(text) == text
        return "@" not in unquote(text) and self.scrubber.scrub_id(text) == text

    def _build_user(self, event: Event) -> Event:
        """Gives the user fields the form of the protocol. Each field with a value stays.

        ``_add_found_data()`` adds the fields that the protocol does not know.
        """
        user = event.get("user")
        if not isinstance(user, dict):
            event.pop("user", None)
            return event
        out: dict[str, Any] = {}
        user_id: Any = user.get("id")
        # Not isinstance(): it loads a lazy object of Django, and that starts a query.
        id_type = type(user_id)
        if issubclass(id_type, str):
            if user_id:
                out["id"] = cut(user_id, 128)
        elif issubclass(id_type, int) and id_type is not bool:
            out["id"] = safe_str(user_id, 128)
        elif issubclass(id_type, _ID_TYPES) or id_type.__name__ == "ObjectId":
            out["id"] = in_budget(safe_str, user_id, 128)
        elif user_id is not None:
            # The text of another object can have an email, a token or a password hash.
            self.logger.error(
                f"The id of the user has the type {type_name_of(id_type)}. The SDK does not "
                "send it. Pass the id, for example `user.id`."
            )
        for name, limit in USER_LIMITS.items():
            if name == "ip_address" and self.scrubber.is_sensitive(name):
                continue  # The app has "ip_address" in scrub_fields.
            text = user_text(user.get(name))
            if text:
                out[name] = cut(text, limit)
        if isinstance(user.get("data"), dict) and user["data"]:
            out["data"] = user["data"]
        if out:
            event["user"] = out
        else:
            event.pop("user", None)
        return event

    def _apply_budget(self, event: Event) -> Event:
        """Cuts each free-form value to the budget of PROTOCOL.md, section 9."""
        if "extra" in event:
            value = serialize(event["extra"])
            event["extra"] = value if isinstance(value, dict) else {"value": value}
        contexts = event.get("contexts")
        if isinstance(contexts, dict):
            out: dict[str, Any] = {}
            for name, context in list(contexts.items())[:MAX_KEYS]:
                if isinstance(context, dict):
                    value = serialize(context, max_depth=MAX_DEPTH - 1)
                    out[cut(str(name), 200)] = value if isinstance(value, dict) else {}
            event["contexts"] = out
        elif "contexts" in event:
            del event["contexts"]
        tags = event.get("tags")
        if isinstance(tags, dict):
            clean: dict[str, str] = {}
            for key, tag in list(tags.items())[:200]:
                name = str(key)
                if not name or len(name) > 64:
                    continue
                if isinstance(tag, bool):
                    clean[name] = "true" if tag else "false"
                elif isinstance(tag, (str, int, float)):
                    clean[name] = cut(str(tag), 200)
            event["tags"] = clean
        fingerprint = event.get("fingerprint")
        if isinstance(fingerprint, list):
            parts = [
                cut(str(part), 200) for part in fingerprint if isinstance(part, (str, int, float))
            ]
            if parts:
                event["fingerprint"] = parts
            else:
                del event["fingerprint"]
        crumbs = event.get("breadcrumbs")
        if isinstance(crumbs, list):
            kept = []
            for crumb in crumbs[-MAX_BREADCRUMBS:]:
                if isinstance(crumb, dict) and "timestamp" in crumb:
                    crumb = _cut_texts(crumb, {"message": MAX_MESSAGE})
                    if "data" in crumb:
                        data = serialize(crumb["data"], max_depth=3)
                        crumb["data"] = data if isinstance(data, dict) else {"value": data}
                    kept.append(crumb)
            event["breadcrumbs"] = kept
        request = event.get("request")
        if isinstance(request, dict):
            request = _cut_texts(request, {"url": 2048, "query": 8192})
            if isinstance(request.get("body"), str):
                request["body"] = cut_body(request["body"])
            for name in ("query", "body", "headers", "env", "cookies"):
                if name in request and not (name == "query" and isinstance(request[name], str)):
                    request[name] = serialize(request[name])
            event["request"] = request
        user = event.get("user")
        if isinstance(user, dict) and "data" in user:
            data = serialize(user["data"], max_depth=3)
            event["user"] = {**user, "data": data if isinstance(data, dict) else {"value": data}}
        limits = {
            "transaction": 200,
            "logger": 64,
            "environment": 64,
            "release": 200,
            "dist": 64,
            "server_name": 256,
        }
        return _cut_texts(event, limits)

    def _scrub(self, event: Event) -> Event:
        """Applies the scrub rules to each part of the event.

        The rules have a limit for the work on one event. After it, a text becomes
        [Truncated]. So the parts that tell most about the error come first.
        """
        scrubber = self.scrubber.for_event()
        message = event.get("message")
        if isinstance(message, dict):
            message = dict(message)
            if isinstance(message.get("formatted"), str):
                message["formatted"] = scrubber.scrub_text(message["formatted"])
            if "params" in message:
                message["params"] = scrubber.scrub_deep(message["params"])
            event["message"] = message
        exceptions = event.get("exceptions")
        if isinstance(exceptions, list):
            event["exceptions"] = [_scrub_exception(scrubber, item) for item in exceptions]
        stacktrace = event.get("stacktrace")
        if isinstance(stacktrace, dict) and isinstance(stacktrace.get("frames"), list):
            frames = [_scrub_frame(scrubber, frame) for frame in stacktrace["frames"]]
            event["stacktrace"] = {**stacktrace, "frames": frames}
        # It can be the template of the route.
        transaction = event.get("transaction")
        transaction = transaction if isinstance(transaction, str) else ""
        if transaction:
            event["transaction"] = scrubber.scrub_path(scrubber.scrub_text(transaction))
        user = event.get("user")
        if isinstance(user, dict):
            event["user"] = _scrub_user(scrubber.for_user(), user)
        tags = event.get("tags")
        if isinstance(tags, dict):
            event["tags"] = scrubber.scrub_tags(tags)
        _scrub_data(scrubber, event)
        contexts = event.get("contexts")
        if isinstance(contexts, dict) and isinstance(contexts.get("exception"), dict):
            # A login code can be in the field "code" of an exception.
            contexts["exception"] = {
                key: scrubber.scrub_path(value)
                if key in SAFE_FIELDS and isinstance(value, str)
                else value
                for key, value in contexts["exception"].items()
            }
        request = event.get("request")
        if isinstance(request, dict):
            # A client writes this data, so it has its own limit.
            event["request"] = _scrub_request(self.scrubber, dict(request), transaction)
        return event

    def _fit_size(self, event: Event, added: dict[str, list[str]]) -> tuple[Event, int] | None:
        """Makes sure that the JSON of the event is 1 MiB or less.

        It removes the least useful data first. The data that the SDK found itself goes
        before the data of the app.
        """
        size = _size(event)
        if size <= MAX_EVENT_BYTES:
            return event, size
        steps: list[Callable[[Event], Event]] = [
            lambda value: _drop_added(value, added),
            lambda value: _map_frames(value, lambda frame: _without(frame, "vars")),
            _drop_body,
            _last_breadcrumbs,
            _drop_extra,
            lambda value: _map_frames(value, lambda frame: _without(frame, "context")),
        ]
        for step in steps:
            event = step(event)
            size = _size(event)
            if size <= MAX_EVENT_BYTES:
                return event, size
        self.logger.error(
            "The SDK dropped an event that was larger than 1 MiB after it removed optional data.",
            repeat=self.logger.debug_enabled,
        )
        return None

    def _make_transport(self) -> Transport | None:
        options = self.options
        if options.transport is not None:
            state = getattr(options.transport, "state", None)
            self.state = state if isinstance(state, SendState) else None
            return options.transport
        if not options.enabled:
            return None
        self._off_cause = "that the URL or the key is not valid"
        if not options.url or not options.key:
            self._off_cause = "that MOTHTRAP_URL or MOTHTRAP_KEY has no value"
            self.logger.error(
                "The SDK has no URL or no key, so it sends nothing. "
                "Set MOTHTRAP_URL and MOTHTRAP_KEY."
            )
            return None
        problem = url_problem(options.url)
        if problem is not None:
            self.logger.error(problem + " The SDK is off.")
            return None
        if not is_header_safe(options.key):
            self.logger.error(
                "The key has a space, a control character or a non-ASCII character. "
                "Copy the server key again and set MOTHTRAP_KEY. The SDK is off."
            )
            return None
        warning = key_problem(options.key)
        if warning is not None:
            self.logger.error(warning)
        self.state = SendState()
        return HttpTransport(
            options.url,
            options.key,
            self.logger,
            timeout=options.timeout,
            max_retries=options.max_retries,
            max_retry_wait=options.max_retry_wait,
            compress=options.compress,
            outage_pause=options.outage_pause,
            state=self.state,
        )


def _mark_of(error: BaseException, scope: Scope | None = None) -> _Mark | None:
    """The mark, or None when a new request started after the capture.

    An app can raise one exception object again in each request, for example from a
    connection pool.
    """
    mark = attributes(error).get(CAPTURED_MARKER)
    return mark if isinstance(mark, _Mark) and mark > (scope or read_scope()).started else None


def _event_texts(event: Event) -> Iterator[str]:
    """The texts of an event in the shape of the protocol, for ``ignore_messages``."""
    message = event.get("message")
    found = [message]
    if isinstance(message, dict):
        found = [message.get("formatted"), message.get("template")]
    exceptions = event.get("exceptions")
    if isinstance(exceptions, list) and exceptions and isinstance(exceptions[0], dict):
        found.append(exceptions[0].get("message"))
    for text in found:
        if isinstance(text, str):
            yield text


def _read_fields(fields: Fields | None) -> Mapping[str, Any]:
    return (fields() if callable(fields) else fields) or {}


def _scrub_user(scrubber: Scrubber, user: dict[str, Any]) -> dict[str, Any]:
    return {
        key: scrubber.scrub_deep(value)
        if not isinstance(value, str)
        # The digits of an id can pass the check of a card number.
        else scrubber.scrub_id(value)
        if key in ("id", "username")
        else scrubber.scrub_text(value)
        for key, value in user.items()
    }


def _scrub_request(scrubber: Scrubber, request: dict[str, Any], transaction: str) -> dict[str, Any]:
    raw_headers = request.get("headers")
    headers = raw_headers if isinstance(raw_headers, dict) else {}
    content_type = next(
        (str(value) for name, value in headers.items() if str(name).lower() == "content-type"),
        "",
    )
    form = content_type.strip().lower().startswith("application/x-www-form-urlencoded")
    # Each of the two parts has its own limit, so long headers do not remove the body.
    rules, body_rules = scrubber.for_request()
    if isinstance(request.get("url"), str):
        request["url"] = rules.scrub_url(request["url"], transaction)
    for name in ("query", "headers", "env", "cookies", "body"):
        scrubber = body_rules if name == "body" else rules
        if name not in request:
            continue
        value = request[name]
        if name == "query" and isinstance(value, str):
            request[name] = scrubber.scrub_query_string(value)
        elif name == "query":
            request[name] = scrubber.scrub_query(value)
        elif name == "body" and isinstance(value, str):
            request[name] = scrubber.scrub_body(value, form)
        elif name == "headers" and isinstance(value, dict):
            request[name] = scrubber.scrub_headers(value)
        elif name == "cookies":
            request[name] = scrubber.scrub_cookies(value)
        else:
            request[name] = scrubber.scrub_input(value)
    return request


def _scrub_data(scrubber: Scrubber, event: Event) -> None:
    """Scrubs the contexts, the breadcrumbs, ``extra`` and the local variables, small values first.

    One large value can use the limit of the event. The small values, for example the id of an
    order, tell most about the error.
    """
    parts: list[tuple[Any, Any, Callable[[Any, Any], Any]]] = []
    if isinstance(event.get("contexts"), dict):
        contexts = event["contexts"] = dict(event["contexts"])
        parts += [(contexts, name, scrubber.scrub_context) for name in contexts]
    if isinstance(event.get("extra"), dict):
        extra = event["extra"] = dict(event["extra"])
        rule = scrubber.for_fields(extra)
        parts += [(extra, key, rule) for key in extra]
    if isinstance(event.get("breadcrumbs"), list):
        crumbs = event["breadcrumbs"] = list(event["breadcrumbs"])
        # The last ones tell most about the error.
        indexes = range(len(crumbs) - 1, -1, -1)
        parts += [(crumbs, i, lambda crumb, _: _scrub_breadcrumb(scrubber, crumb)) for i in indexes]
    exceptions = event.get("exceptions")
    frames = [
        frame
        for part in (event.get("stacktrace"), *(exceptions if isinstance(exceptions, list) else ()))
        if isinstance(part, dict) and isinstance(part.get("frames"), list)
        for frame in part["frames"]
        if isinstance(frame, dict) and "vars" in frame
    ]
    parts += [(frame, "vars", lambda value, _: scrubber.scrub_deep(value)) for frame in frames]
    for target, key, scrub in sorted(parts, key=lambda part: _length(part[0][part[1]])):
        value = target[key]
        clean = scrub(_small_first(value), key)
        if isinstance(value, dict) and isinstance(clean, dict) and value.keys() == clean.keys():
            # The fields go back to their order.
            clean = {name: clean[name] for name in value}
        target[key] = clean


def _small_first(value: Any) -> Any:
    """Sorts the fields of a large object by their size.

    A large field then does not use the limit of the small fields after it.
    """
    if not isinstance(value, dict) or _length(value) < _LARGE:
        return value
    return dict(sorted(value.items(), key=lambda item: _length(item[1])))


def _length(value: Any) -> int:
    """The number of characters of a value as JSON."""
    try:
        return len(json.dumps(value))
    except (TypeError, ValueError, RecursionError):
        return sys.maxsize


def _scrub_breadcrumb(scrubber: Scrubber, crumb: Any) -> Any:
    if not isinstance(crumb, dict):
        return crumb
    crumb = dict(crumb)
    if "data" in crumb:
        crumb["data"] = scrubber.scrub_crumb(crumb["data"])
    if isinstance(crumb.get("message"), str):
        crumb["message"] = scrubber.scrub_text(crumb["message"])
    return crumb


def _scrub_exception(scrubber: Scrubber, item: Any) -> Any:
    if not isinstance(item, dict):
        return item
    item = dict(item)
    if isinstance(item.get("message"), str):
        item["message"] = scrubber.scrub_text(item["message"])
    mechanism = item.get("mechanism")
    if isinstance(mechanism, dict) and "data" in mechanism:
        data = scrubber.scrub_deep(mechanism["data"])
        item["mechanism"] = {**mechanism, "data": data}
    if isinstance(item.get("frames"), list):
        item["frames"] = [_scrub_frame(scrubber, frame) for frame in item["frames"]]
    return item


def _scrub_frame(scrubber: Scrubber, frame: Any) -> Any:
    """Scrubs the source lines of a frame. ``_scrub_data`` scrubs its local variables."""
    if not isinstance(frame, dict):
        return frame
    frame = dict(frame)
    context = frame.get("context")
    if isinstance(context, dict):
        context = dict(context)
        for side in ("pre", "post"):
            if isinstance(context.get(side), list):
                context[side] = [
                    scrubber.scrub_line(line) if isinstance(line, str) else line
                    for line in context[side]
                ]
        if isinstance(context.get("line"), str):
            context["line"] = scrubber.scrub_line(context["line"])
        frame["context"] = context
    return frame


def _cut_texts(source: Mapping[str, Any], limits: Mapping[str, int]) -> dict[str, Any]:
    out = dict(source)
    for name, limit in limits.items():
        if isinstance(out.get(name), str):
            out[name] = cut(out[name], limit)
    return out


def _cut_event(event: Event) -> Event:
    """Cuts the message, the exceptions and the frames that the app wrote itself.

    The SDK cuts its own when it builds them. The rules of the scrubber need time for each
    character, and they run in the thread of the app.
    """
    out = _with_lists(event, "exceptions", "breadcrumbs")
    message = out.get("message")
    if isinstance(message, dict):
        message = _cut_texts(message, {"formatted": MAX_MESSAGE, "template": MAX_MESSAGE})
        if "params" in message:
            message["params"] = serialize(message["params"], max_depth=3)
        out["message"] = message
    if isinstance(out.get("exceptions"), list):
        out["exceptions"] = [_cut_exception(item) for item in out["exceptions"][:MAX_EXCEPTIONS]]
    if isinstance(out.get("stacktrace"), dict):
        out["stacktrace"] = _cut_frames(out["stacktrace"])
    return out


def _cut_exception(item: Any) -> Any:
    if not isinstance(item, dict):
        return item
    item = _cut_frames(_cut_texts(item, {"type": 256, "module": 256, "message": MAX_MESSAGE}))
    mechanism = item.get("mechanism")
    if isinstance(mechanism, dict) and "data" in mechanism:
        item["mechanism"] = {**mechanism, "data": serialize(mechanism["data"], max_depth=3)}
    return item


def _with_lists(source: Mapping[str, Any], *names: str) -> dict[str, Any]:
    """Changes a tuple to a list, because the rules read only lists."""
    return {
        key: list(value) if key in names and isinstance(value, tuple) else value
        for key, value in source.items()
    }


def _cut_frames(source: dict[str, Any]) -> dict[str, Any]:
    source = _with_lists(source, "frames")
    if not isinstance(source.get("frames"), list):
        return source
    frames = []
    for frame in limit_frames(source["frames"]):
        if isinstance(frame, dict):
            frame = dict(frame)
            for name, depth in (("vars", 4), ("context", 2)):
                if name in frame:
                    frame[name] = serialize(frame[name], max_depth=depth)
        frames.append(frame)
    return {**source, "frames": frames}


def _size(event: Event) -> int:
    text = json.dumps(event, ensure_ascii=False, separators=(",", ":"), default=str)
    return len(text.encode("utf-8", "replace"))


def _without(frame: Any, key: str) -> Any:
    if isinstance(frame, dict) and key in frame:
        frame = dict(frame)
        del frame[key]
    return frame


def _map_frames(event: Event, change: Callable[[Any], Any]) -> Event:
    exceptions = event.get("exceptions")
    if isinstance(exceptions, list):
        event = {
            **event,
            "exceptions": [
                {**item, "frames": [change(frame) for frame in item.get("frames", [])]}
                if isinstance(item, dict)
                else item
                for item in exceptions
            ],
        }
    stacktrace = event.get("stacktrace")
    if isinstance(stacktrace, dict) and isinstance(stacktrace.get("frames"), list):
        frames = [change(frame) for frame in stacktrace["frames"]]
        event = {**event, "stacktrace": {"frames": frames}}
    return event


def _add_values(
    target: dict[str, Any], values: Mapping[str, Any], names: list[str], prefix: str = ""
) -> None:
    """Adds values with a small budget. A name that ``target`` has gets the prefix.

    With no prefix, only the value of ``target`` stays.
    """
    if not values:
        return
    copy = serialize(values, max_nodes=MAX_ADDED_NODES)
    for key, value in copy.items():
        name = key if key not in target else f"{prefix}{key}"
        if name in target or len(target) >= MAX_KEYS:
            continue
        target[name] = value
        names.append(name)


def _drop_added(event: Event, added: dict[str, list[str]]) -> Event:
    """Removes the data that the SDK found itself."""
    out = dict(event)
    for part, names in added.items():
        holder = out.get(part)
        inner = holder.get("data") if part == "user" and isinstance(holder, dict) else holder
        if not names or not isinstance(inner, dict):
            continue
        rest = {key: value for key, value in inner.items() if key not in names}
        out[part] = {**holder, "data": rest} if part == "user" else rest  # type: ignore[dict-item]
        if part == "user" and not rest:
            del out[part]["data"]
        if not out[part]:
            del out[part]
    return out


def _drop_body(event: Event) -> Event:
    request = event.get("request")
    if isinstance(request, dict) and "body" in request:
        request = {key: value for key, value in request.items() if key != "body"}
        request["body_omitted"] = "too_large"
        return {**event, "request": request}
    return event


def _last_breadcrumbs(event: Event) -> Event:
    crumbs = event.get("breadcrumbs")
    if isinstance(crumbs, list):
        return {**event, "breadcrumbs": crumbs[-10:]}
    return event


def _drop_extra(event: Event) -> Event:
    if "extra" in event:
        note = "The SDK removed extra because the event was larger than 1 MiB."
        return {**event, "extra": {"_mothtrap": note}}
    return event

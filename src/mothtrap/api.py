"""The module functions of the SDK and the global client.

Each function does nothing before ``init()``. Each function catches its own
errors. The SDK never throws into the app.
"""

from __future__ import annotations

import atexit
import importlib
import logging
import sys
import threading
import time
from collections.abc import Callable, Iterable, Mapping, Sequence
from typing import Any

from mothtrap import _fork, _logger
from mothtrap.client import Client
from mothtrap.options import (
    MAX_QUEUE_BYTES,
    OUTAGE_PAUSE_SECONDS,
    UNSET,
    BeforeBreadcrumb,
    BeforeSend,
    ExceptionRule,
    Patterns,
    RequestBodyPolicy,
    build_options,
)
from mothtrap.scope import Scope, writable_scope
from mothtrap.transport import Transport

_client: Client | None = None
# A signal handler or a __del__ of the app can call init() or close() on the thread
# that holds this lock. Each step in the lock is safe for a nested call.
_lock = threading.RLock()
_atexit_registered = False
# The clients that a later init() replaced. Their threads can still send.
_replaced: list[Client] = []


class _LockRepair:
    """Gives the module a new lock in a child process."""

    def after_fork(self) -> None:
        global _lock
        _lock = threading.RLock()
        _replaced.clear()


_lock_repair = _LockRepair()
_fork.track(_lock_repair)


def init(
    url: str | None = None,
    key: str | None = None,
    *,
    enabled: bool | str | None = UNSET,
    environment: str | None = None,
    release: str | None = None,
    dist: str | None = None,
    server_name: str | None = None,
    sample_rate: float = 1.0,
    before_send: BeforeSend | None = None,
    before_breadcrumb: BeforeBreadcrumb | None = None,
    ignore_exceptions: Iterable[ExceptionRule] | ExceptionRule = (),
    ignore_messages: Patterns = (),
    ignore_transactions: Patterns = (),
    ignore_loggers: Patterns = (),
    min_level: str | int | None = None,
    tags: Mapping[str, object] | None = None,
    max_breadcrumbs: int = 50,
    send_user_email: bool = False,
    send_user_name: bool = False,
    send_user_ip: bool = False,
    send_exception_properties: bool = False,
    in_app_include: Iterable[str] | str = (),
    in_app_exclude: Iterable[str] | str = (),
    project_root: str | None = None,
    context_lines: int = 5,
    include_frame_vars: bool = False,
    attach_stacktrace: bool = False,
    request_body: RequestBodyPolicy = "never",
    request_headers: Iterable[str] | str = (),
    scrub: bool = True,
    scrub_fields: Iterable[str] | str = (),
    scrub_allow: Iterable[str] | str = (),
    timeout: float = 5.0,
    max_retries: int = 3,
    max_retry_wait: float = 10.0,
    compress: bool = True,
    max_queue_size: int = 500,
    max_queue_bytes: int = MAX_QUEUE_BYTES,
    outage_pause: float = OUTAGE_PAUSE_SECONDS,
    shutdown_timeout: float = 2.0,
    register_error_handlers: bool = True,
    logging_breadcrumb_level: int | str | None = logging.INFO,
    logging_event_level: int | str | None = None,
    asyncio_task_errors: bool = True,
    debug: bool | str | None = None,
    logger: Callable[[str], None] | None = None,
    transport: Transport | None = None,
) -> Client:
    """Makes the global client. README.md lists each option.

    ``url`` and ``key`` read ``MOTHTRAP_URL`` and ``MOTHTRAP_KEY`` when they
    are not given. A second call replaces the client. The thread of the old
    client sends its queued events, and ``init()`` does not wait for it.
    """
    global _client, _atexit_registered
    options = build_options(
        url=url,
        key=key,
        enabled=enabled,
        environment=environment,
        release=release,
        dist=dist,
        server_name=server_name,
        sample_rate=sample_rate,
        before_send=before_send,
        before_breadcrumb=before_breadcrumb,
        ignore_exceptions=ignore_exceptions,
        ignore_messages=ignore_messages,
        ignore_transactions=ignore_transactions,
        ignore_loggers=ignore_loggers,
        min_level=min_level,
        tags=tags,
        max_breadcrumbs=max_breadcrumbs,
        send_user_email=send_user_email,
        send_user_name=send_user_name,
        send_user_ip=send_user_ip,
        send_exception_properties=send_exception_properties,
        in_app_include=in_app_include,
        in_app_exclude=in_app_exclude,
        project_root=project_root,
        context_lines=context_lines,
        include_frame_vars=include_frame_vars,
        attach_stacktrace=attach_stacktrace,
        request_body=request_body,
        request_headers=request_headers,
        scrub=scrub,
        scrub_fields=scrub_fields,
        scrub_allow=scrub_allow,
        timeout=timeout,
        max_retries=max_retries,
        max_retry_wait=max_retry_wait,
        compress=compress,
        max_queue_size=max_queue_size,
        max_queue_bytes=max_queue_bytes,
        outage_pause=outage_pause,
        shutdown_timeout=shutdown_timeout,
        register_error_handlers=register_error_handlers,
        logging_breadcrumb_level=logging_breadcrumb_level,
        logging_event_level=logging_event_level,
        asyncio_task_errors=asyncio_task_errors,
        debug=debug,
        logger=logger,
        transport=transport,
    )
    client = Client(options)
    with _lock:
        old, _client = _client, client
        if not _atexit_registered:
            _atexit_registered = True
            atexit.register(_shutdown)
    if old is not None:
        old.close(0.0)
        _replaced[:] = [item for item in _replaced if not item.join(0.0)]
        if not old.join(0.0):
            _replaced.append(old)

    # The integrations import this module, so the imports are here.
    from mothtrap.integrations import excepthook
    from mothtrap.integrations import logging as logging_integration
    from mothtrap.integrations import multiprocessing as multiprocessing_integration

    if options.register_error_handlers:
        excepthook.install()
        client.add_integration("excepthook")
        client.add_integration("threading")
    else:
        excepthook.uninstall()
    task_errors = options.register_error_handlers and options.asyncio_task_errors
    if logging_integration.install(
        options.logging_breadcrumb_level, options.logging_event_level, task_errors
    ):
        client.add_integration("logging")
    if task_errors:
        client.add_integration("asyncio")
    for package, title in (("celery", "Celery"), ("rq", "RQ")):
        name = f"mothtrap.integrations.{package}"
        integration = sys.modules.get(name)
        if (options.register_error_handlers and package in sys.modules) or (
            integration is not None and integration.is_explicit()
        ):
            try:
                importlib.import_module(name).connect(client)
            except _logger.time_limits:
                raise
            except Exception as error:
                client.logger.failure(f"The {title} integration", error)
    try:
        multiprocessing_integration.connect()
    except _logger.time_limits:
        raise
    except Exception as error:
        client.logger.failure("The multiprocessing integration", error)
    _warn_uwsgi(client)
    return client


def _warn_uwsgi(client: Client) -> None:
    """An old uWSGI runs no threads by default, and the SDK sends from a thread."""
    uwsgi = sys.modules.get("uwsgi")
    if uwsgi is None or getattr(uwsgi, "has_threads", True) or not client.is_enabled():
        return
    monkey = sys.modules.get("gevent.monkey")
    if monkey is not None and monkey.is_module_patched("threading"):
        return
    client.logger.error(
        "uWSGI runs with no threads. The SDK can send no event until the process stops. "
        "Add enable-threads = true to the configuration of uWSGI."
    )


def get_client() -> Client | None:
    """The global client, or None before ``init()``."""
    return _client


def _shutdown(close: bool = True) -> None:
    """Sends the queued events at exit. All the clients share one time limit.

    With ``close`` false, the client stays open for the threads that still run.
    """
    try:
        _finish(close)
    except (KeyboardInterrupt, SystemExit):
        # A signal handler of the app raised it here, or the user pressed Ctrl+C. The
        # process ends already, so the SDK only stops its wait. Else Python writes a
        # traceback, because it ignores an exception of an exit handler.
        pass


def _finish(close: bool) -> None:
    client = _client
    newest = client or (_replaced[-1] if _replaced else None)
    if newest is None:
        return
    deadline = time.monotonic() + newest.options.shutdown_timeout
    if client is not None:
        if close:
            from mothtrap.integrations import excepthook

            excepthook.capture_last()
            client.close()
        else:
            client.finish_child()
    for old in _replaced:
        old.join(max(0.0, deadline - time.monotonic()))


def capture_exception(
    error: BaseException | None = None,
    *,
    level: str | int | None = None,
    mechanism: Mapping[str, Any] | None = None,
) -> str | None:
    """Sends an exception. Returns the event id, or None.

    With no argument, it sends the exception of the current ``except`` block.
    A second capture of the same exception object does nothing, unless a new
    request started after the first one.
    """
    client = _client
    if client is None:
        return None
    try:
        return client.capture_exception(error, level=level, mechanism=mechanism)
    except _logger.time_limits:
        raise
    except Exception:  # For example, the app is near the recursion limit.
        return None


def capture_message(
    message: str,
    level: str | int = "info",
    params: Mapping[str, Any] | Sequence[Any] | None = None,
) -> str | None:
    """Sends a message. A placeholder such as ``{order}`` takes its value from params."""
    client = _client
    if client is None:
        return None
    try:
        return client.capture_message(message, level, params)
    except _logger.time_limits:
        raise
    except Exception:
        return None


def capture_event(event: dict[str, Any]) -> str | None:
    """Sends an event in the shape of the protocol."""
    client = _client
    if client is None:
        return None
    try:
        return client.capture_event(event)
    except _logger.time_limits:
        raise
    except Exception:
        return None


def add_breadcrumb(
    message: str | None = None,
    category: str | None = None,
    *,
    type: str = "default",
    level: str | int = "info",
    data: Mapping[str, Any] | None = None,
) -> None:
    """Adds a breadcrumb to the scope of the current thread, task or request."""
    client = _client
    if client is None:
        return
    try:
        client.add_breadcrumb(message, category, type=type, level=level, data=data)
    except _logger.time_limits:
        raise
    except Exception:
        pass


def _change_scope(change: Callable[[Scope], None]) -> None:
    client = _client
    if client is None:
        return
    try:
        change(writable_scope())
    except _logger.time_limits:
        raise
    except Exception as failure:
        try:
            client.logger.failure("The change of the scope", failure)
        except _logger.time_limits:
            raise
        except Exception:
            pass


def set_user(user: Mapping[str, Any] | None) -> None:
    """Sets the user of the current scope. Give None to remove it.

    Each field that you give goes out, except the credentials. An object that is not a
    dict, for example a database record, gives only its id.
    """

    given: object = user

    def change(scope: Scope) -> None:
        scope.set_user(user)
        if given is not None and not isinstance(given, Mapping) and _client is not None:
            _client.logger.debug(
                "set_user() got an object that is not a dict. The SDK takes only its id."
            )

    _change_scope(change)


def set_tag(key: str, value: object) -> None:
    """Sets a tag of the current scope."""
    _change_scope(lambda scope: scope.set_tag(key, value))


def set_tags(tags: Mapping[str, object]) -> None:
    """Sets more than one tag of the current scope."""
    _change_scope(lambda scope: scope.set_tags(dict(tags)))


def set_context(name: str, context: Mapping[str, Any] | None) -> None:
    """Sets a context. A context must be a dict. Give None to remove it."""
    _change_scope(lambda scope: scope.set_context(name, dict(context) if context else None))


def set_extra(key: str, value: Any) -> None:
    """Sets a value of ``extra`` in the current scope."""
    _change_scope(lambda scope: scope.set_extra(key, value))


def set_fingerprint(fingerprint: Sequence[str] | None) -> None:
    """Sets the grouping override. ``{{ default }}`` means the default hash."""
    _change_scope(lambda scope: scope.set_fingerprint(list(fingerprint) if fingerprint else None))


def set_transaction(transaction: str | None) -> None:
    """Sets the transaction: the route, the job or the command."""
    _change_scope(lambda scope: scope.set_transaction(transaction))


def set_level(level: str | None) -> None:
    """Sets the level of the next events of the current scope."""
    _change_scope(lambda scope: scope.set_level(level))


def last_event_id() -> str | None:
    """The id of the last event that the global client captured."""
    client = _client
    return client.last_event_id if client is not None else None


def flush(timeout: float = 2.0) -> bool:
    """Sends the queued events now. Returns False when the time is over."""
    client = _client
    return True if client is None else client.flush(timeout)


def close(timeout: float | None = None) -> bool:
    """Sends the queued events, then stops the global client."""
    global _client
    from mothtrap.integrations import logging as logging_integration

    with _lock:
        client, _client = _client, None
        logging_integration.uninstall()
    return True if client is None else client.close(timeout)

"""Sends batches to POST /api/ingest/v1/batch.

The HTTP transport obeys the answers of PROTOCOL.md, sections 6 and 7: the
retry rules, ``Retry-After``, ``Mothtrap-Rate-Limits``, the split on 413 and
the turn-off state. After a send that fails, an outage pause starts: the SDK
drops the events and opens no connection until the pause ends. The background
worker collects the items in a bounded queue and sends them in batches from
its own thread, so the app never waits for the network.

No loss is silent. A pause and a rate limit write one line when they start.
When the process ends, each worker that has unsent events writes one line.
"""

from __future__ import annotations

import atexit
import email.utils
import gzip
import json
import os
import queue
import random
import threading
import time
import urllib.parse
import weakref
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any, Protocol, runtime_checkable

from mothtrap import _fork
from mothtrap._http import HttpClient, HttpResponse, NetworkError, UrllibClient
from mothtrap._logger import SdkLogger, Work, end_work, is_busy, start_work
from mothtrap._marks import is_current
from mothtrap._version import PROTOCOL, SDK_NAME, VERSION
from mothtrap.event import format_time
from mothtrap.options import MAX_QUEUE_BYTES, OUTAGE_PAUSE_SECONDS

# mypy needs this list to accept an import of the HTTP client names from here.
__all__ = [
    "BackgroundWorker",
    "HttpClient",
    "HttpResponse",
    "HttpTransport",
    "MemoryTransport",
    "NetworkError",
    "SendResult",
    "SendState",
    "Transport",
    "UrllibClient",
    "retry_after",
]

Item = dict[str, Any]

MAX_ITEMS = 100
MAX_BATCH_BYTES = 5 * 1024 * 1024
GZIP_OVER = 1024
# The total time of the requests and the waits of one batch.
MAX_RETRY_SECONDS = 15.0
TURN_OFF_SECONDS = 600.0
# The limit of a Retry-After when the answer has no Mothtrap error code.
MAX_FOREIGN_WAIT_SECONDS = 3600.0
# The limit of one request, with the body of the answer.
MAX_REQUEST_SECONDS = 10.0

WORKER_MAX_ITEMS = 50
WORKER_MAX_BYTES = 1024 * 1024
WORKER_MAX_SECONDS = 5.0
# After this time, a start of the background thread that did not end counts as failed.
THREAD_START_SECONDS = 5.0


_TURN_OFF_STATUSES = frozenset((401, 403, 404, 405))
_RETRY_STATUSES = frozenset((408, 500, 502, 503, 504))


@dataclass
class SendResult:
    """The result of one request. ``status`` is None for a network error."""

    status: int | None
    code: str | None = None
    message: str | None = None
    items: list[dict[str, Any]] = field(default_factory=list)
    project_id: int | None = None
    ids: list[str] = field(default_factory=list)
    attempts: int = 1
    protocol: str | None = None
    # True when Mothtrap answered with the result of each item.
    is_final: bool = False


@runtime_checkable
class Transport(Protocol):
    """Sends one list of items. The background worker calls it."""

    def send(self, items: list[Item], sdk: dict[str, Any]) -> list[SendResult]: ...


class SendState:
    """The turn-off state, the rate limits and the outage pause.

    PROTOCOL.md, sections 6 and 7. After the end of an outage pause, the state
    stays in the probe phase until the server answers: the next send is one
    request with no retry.
    """

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._disabled_until = 0.0
        self._disabled_reason: str | None = None
        self._blocks: dict[str, float] = {}
        self._pause_until: float | None = None
        self.dropped: dict[str, int] = {}
        # The status and the code of the answer that turned the client off.
        self.refusal: str | None = None
        # Why the last send failed, for the log line at the exit.
        self.cause: str | None = None
        # True after the start of a close. Then the worker writes one line at its
        # end, in place of the lines of a pause and of a rate limit.
        self.is_closing = False
        _fork.track(self)

    def after_fork(self) -> None:
        self._lock = threading.Lock()

    def pause(self, seconds: float) -> None:
        """Starts an outage pause: the SDK drops the items and opens no connection.

        It never makes an active pause shorter.
        """
        until = time.monotonic() + seconds
        with self._lock:
            self._pause_until = max(self._pause_until or until, until)

    def resume(self) -> None:
        """Ends the outage pause and its probe phase. The server is back."""
        with self._lock:
            self._pause_until = None

    def is_paused(self) -> bool:
        until = self._pause_until
        return until is not None and time.monotonic() < until

    def needs_probe(self) -> bool:
        """True after a pause, until the server answers."""
        until = self._pause_until
        return until is not None and time.monotonic() >= until

    def disabled_reason(self) -> str | None:
        with self._lock:
            if self._disabled_reason is not None and time.monotonic() < self._disabled_until:
                return self._disabled_reason
            return None

    def disable(self, reason: str, seconds: float = TURN_OFF_SECONDS) -> None:
        with self._lock:
            self._disabled_reason = reason
            self._disabled_until = time.monotonic() + seconds

    def refusal_cause(self) -> str:
        """The cause for the debug log after an answer that turns the client off."""
        answer = self.refusal or self._disabled_reason or "an error"
        return f"that the server refused the key or the URL with {answer}"

    def block(self, types: list[str], seconds: float) -> None:
        """Blocks item types for a time. An empty list blocks all types."""
        until = time.monotonic() + seconds
        with self._lock:
            for item_type in types or ["*"]:
                self._blocks[item_type] = max(self._blocks.get(item_type, 0.0), until)

    def is_blocked(self, item_type: str) -> bool:
        return self.blocked_for(item_type) > 0

    def blocked_for(self, item_type: str) -> float:
        """The seconds until the end of the block of an item type, or 0."""
        with self._lock:
            until = max(self._blocks.get("*", 0.0), self._blocks.get(item_type, 0.0))
        return max(0.0, until - time.monotonic())

    def count_dropped(self, item_type: str, count: int = 1) -> None:
        with self._lock:
            self.dropped[item_type] = self.dropped.get(item_type, 0) + count

    def apply_rate_limit_header(self, header: str | None) -> bool:
        """Reads a Mothtrap-Rate-Limits header and blocks the types in it."""
        if not header or not header.strip():
            return False
        applied = False
        for entry in header.split(","):
            parts = entry.strip().split(":")
            if len(parts) < 3:
                continue
            seconds = _whole_seconds(parts[0])
            if seconds is None:
                continue
            self.block([part for part in parts[1].split(";") if part], seconds)
            applied = True
        return applied


def _whole_seconds(value: str) -> float | None:
    value = value.strip()
    return float(value) if value.isascii() and value.isdigit() else None


def retry_after(value: str | None, code: str | None = None) -> float | None:
    """Reads Retry-After: whole seconds, or an HTTP date. None for another value.

    With no Mothtrap error code, the answer is from a proxy or from another
    server. Then the wait is 1 hour at most.
    """
    if value is None:
        return None
    seconds = _whole_seconds(value)
    if seconds is None:
        try:
            moment = email.utils.parsedate_to_datetime(value.strip())
            seconds = max(0.0, moment.timestamp() - time.time())
        except (TypeError, ValueError, IndexError, OverflowError):
            return None
    return seconds if code else min(seconds, MAX_FOREIGN_WAIT_SECONDS)


class HttpTransport:
    """Sends batches with the retry rules of PROTOCOL.md, section 7."""

    def __init__(
        self,
        url: str,
        key: str,
        logger: SdkLogger,
        *,
        timeout: float = 5.0,
        max_retries: int = 3,
        max_retry_wait: float = 10.0,
        compress: bool = True,
        outage_pause: float = OUTAGE_PAUSE_SECONDS,
        state: SendState | None = None,
        http: HttpClient | None = None,
        sleep: Callable[[float], None] | None = None,
    ) -> None:
        self._endpoint = url.rstrip("/") + "/api/ingest/v1/batch"
        self._key = key
        self._logger = logger
        logger.hide(key)
        self._timeout = min(timeout, MAX_REQUEST_SECONDS)
        self._max_retries = max_retries
        self._max_retry_wait = max_retry_wait
        self._compress = compress
        self._outage_pause = outage_pause
        self.state = state or SendState()
        self._http: HttpClient = http or UrllibClient()
        self._stopped = threading.Event()
        self._sleep = sleep or self._wait
        _fork.track(self)

    def after_fork(self) -> None:
        stopped = self._stopped.is_set()
        self._stopped = threading.Event()
        if stopped:
            self._stopped.set()

    def __repr__(self) -> str:
        return f"HttpTransport({self._endpoint!r})"

    @property
    def endpoint(self) -> str:
        return self._endpoint

    def stop(self) -> None:
        """Ends each wait for a retry at once. The SDK calls it at shutdown."""
        self._stopped.set()

    def _wait(self, seconds: float) -> None:
        if seconds > 0:
            self._stopped.wait(seconds)

    def send(self, items: list[Item], sdk: dict[str, Any]) -> list[SendResult]:
        try:
            ready = []
            for item in items:
                if self.state.is_blocked(item["type"]):
                    self.state.count_dropped(item["type"])
                    self._logger.lost("a rate limit")
                else:
                    ready.append(item)
            results: list[SendResult] = []
            for chunk in _chunks(ready):
                results.extend(self._send_batch(chunk, sdk, can_split=True))
            return results
        except Exception as error:
            self._logger.failure("The transport", error)
            return []

    def _send_batch(
        self, items: list[Item], sdk: dict[str, Any], can_split: bool
    ) -> list[SendResult]:
        if self.state.disabled_reason() is not None or self.state.is_paused():
            for item in items:
                self.state.count_dropped(item["type"])
            paused = self.state.is_paused()
            cause = "an outage pause" if paused else self.state.refusal_cause()
            self._logger.lost(cause, len(items))
            return []
        # The first send after an outage pause is the probe. It has no retry.
        max_retries = 0 if self.state.needs_probe() else self._max_retries
        ids = [str(item.get("id")) for item in items]
        attempt = 0
        spent = 0.0
        told = False

        def can_retry(wait: float) -> bool:
            return (
                attempt <= max_retries
                and not self._stopped.is_set()
                and spent + wait <= MAX_RETRY_SECONDS
            )

        while True:
            attempt += 1
            headers, body = self._request(items, sdk)
            started = time.monotonic()
            try:
                response = self._http.post(self._endpoint, headers, body, self._timeout)
            except NetworkError as error:
                spent += time.monotonic() - started
                cause = "a timeout" if error.timed_out else f"a network error ({error})"
                self.state.cause = cause
                wait = _backoff(attempt)
                if can_retry(wait):
                    spent += wait
                    self._sleep(wait)
                    continue
                self._start_pause(items, cause)
                return [SendResult(None, "network_error", str(error), ids=ids, attempts=attempt)]

            spent += time.monotonic() - started
            data = response.json()
            code, message = _error_fields(data)
            status = response.status
            result = SendResult(status, code, message, ids=ids, attempts=attempt)

            answer = f"the answer {_status(status, code)}"

            if status == 408 or status >= 500:
                self.state.cause = answer
                header_wait = retry_after(response.header("retry-after"), code)
                wait = _backoff(attempt) if header_wait is None else header_wait
                # max_retry_wait is a limit for the header only, not for the backoff.
                if (
                    status in _RETRY_STATUSES
                    and (header_wait is None or header_wait <= self._max_retry_wait)
                    and can_retry(wait)
                ):
                    spent += wait
                    self._sleep(wait)
                    continue
                self.state.apply_rate_limit_header(_rate_limit_header(response))
                self._start_pause(items, answer, header_wait)
                return [result]

            if not _is_from_mothtrap(status, code, data):
                self._start_pause(
                    items,
                    _foreign_answer(status, response.header("location")),
                    retry_after(response.header("retry-after")),
                )
                return [result]

            # Mothtrap answered, so an outage is over.
            self.state.resume()

            if status < 300 or status == 422:
                self.state.cause = None
                if self.state.apply_rate_limit_header(_rate_limit_header(response)):
                    self._tell_wait("a rate limit of the server")
                return [_result(response, data, code, message, ids, attempt)]

            self.state.cause = answer
            if status == 429:
                header_value = retry_after(response.header("retry-after"), code)
                wait = 60.0 if header_value is None else header_value
                if not self.state.apply_rate_limit_header(_rate_limit_header(response)):
                    self.state.block([], wait)
                retries = wait <= self._max_retry_wait and can_retry(wait)
                # One line for the retries of a batch, and one line for its loss.
                if not (retries and told):
                    self._tell_wait(answer, dropped=0 if retries else len(items))
                    told = True
                if retries:
                    spent += wait
                    self._sleep(wait)
                    continue
                result.code = code or "rate_limited"
                return [result]

            if (status == 413 or code == "too_many_items") and can_split and len(items) > 1:
                half = len(items) // 2
                return [
                    result,
                    *self._send_batch(items[:half], sdk, can_split=False),
                    *self._send_batch(items[half:], sdk, can_split=False),
                ]

            if status in _TURN_OFF_STATUSES:
                self.state.disable(code or str(status))
                self.state.refusal = _status(status, code)
                self._logger.error(_turn_off_message(status, code, message))
                return [result]

            detail = "" if code or data is not None else " with a body that is not JSON"
            self._logger.error(
                f"The server answered {_status(status, code)}{detail}. The SDK dropped the batch.",
                repeat=self._logger.debug_enabled,
            )
            return [result]

    def _request(self, items: list[Item], sdk: dict[str, Any]) -> tuple[dict[str, str], bytes]:
        body = _encode({"sent_at": format_time(), "sdk": sdk, "items": items})
        name = sdk.get("name")
        version = sdk.get("version")
        headers = {
            "Authorization": "Bearer " + self._key,
            "Content-Type": "application/json",
            "Mothtrap-Protocol": PROTOCOL,
            "User-Agent": (
                f"{name if isinstance(name, str) else SDK_NAME}/"
                f"{version if isinstance(version, str) else VERSION}"
            ),
        }
        if self._compress and len(body) > GZIP_OVER:
            body = gzip.compress(body, compresslevel=6)
            headers["Content-Encoding"] = "gzip"
        return headers, body

    def _start_pause(self, items: list[Item], cause: str, header_wait: float | None = None) -> None:
        """Drops the items of the failed send, starts a pause and logs one line."""
        for item in items:
            self.state.count_dropped(item["type"])
        seconds = max(self._outage_pause, header_wait or 0.0)
        self.state.cause = cause
        self.state.pause(seconds)
        if self.state.is_closing:
            return
        self._logger.error(
            f"The send to {_host(self._endpoint)} failed. The cause is {cause}. "
            f"The SDK drops all events for {seconds:.0f} seconds.",
            repeat=True,
        )

    def _tell_wait(self, cause: str, dropped: int = 0) -> None:
        """Logs one line when the SDK drops events because of a rate limit."""
        seconds = self.state.blocked_for("event")
        if seconds > 0:
            self.state.cause = cause
        if self.state.is_closing or (seconds == 0 and dropped == 0):
            return
        text = f"The server {_host(self._endpoint)} limits the events. The cause is {cause}."
        if dropped:
            text += f" The SDK dropped {_events(dropped)}."
        if seconds > 0:
            text += f" The SDK drops all events for {max(1, round(seconds))} seconds."
        self._logger.error(text, repeat=True)


class MemoryTransport:
    """Keeps each batch in memory. Use it in the tests of an app."""

    def __init__(self) -> None:
        self.batches: list[tuple[list[Item], dict[str, Any]]] = []
        self._lock = threading.Lock()

    def send(self, items: list[Item], sdk: dict[str, Any]) -> list[SendResult]:
        with self._lock:
            self.batches.append((list(items), dict(sdk)))
        return [SendResult(202, ids=[str(item.get("id")) for item in items])]

    @property
    def events(self) -> list[dict[str, Any]]:
        """The data of each event item, in the order of the sends."""
        with self._lock:
            return [
                item["data"]
                for items, _ in self.batches
                for item in items
                if item.get("type") == "event"
            ]

    def clear(self) -> None:
        with self._lock:
            self.batches.clear()


class BackgroundWorker:
    """Collects items in a bounded queue and sends them from one thread.

    It sends a batch at 50 items, at 1 MiB of JSON, 5 seconds after the first
    item, or at a flush (PROTOCOL.md, section 2, "Batching"). The queue has a
    limit by count and by bytes. The limits include the batch that the thread
    sends now, with its retries. When the queue is full, the worker drops the
    new item and writes a debug log. When an outage pause starts, the worker
    drops the items that wait.

    A thread must have the mark of ``_logger.Work`` before it takes a lock of
    the worker.

    gevent can replace the threads after ``init()``. Then the background thread is
    a greenlet, and a wait for a native queue stops all the greenlets. Thus the
    worker makes its locks and its queue again before it starts its thread.
    """

    def __init__(
        self,
        transport: Transport,
        sdk: Callable[[], dict[str, Any]],
        logger: SdkLogger,
        max_queue_size: int = 500,
        max_queue_bytes: int = MAX_QUEUE_BYTES,
        state: SendState | None = None,
    ) -> None:
        self._transport = transport
        self._sdk = sdk
        self._logger = logger
        self._max = max_queue_size
        self._max_bytes = max_queue_bytes
        self._state = state
        self._closed = False
        self._failure: str | None = None
        self._reset()
        _fork.track(self)
        _workers.add(self)

    def after_fork(self) -> None:
        # The thread and the queue of the parent are gone in the child.
        self._reset()

    def _make_locks(self) -> None:
        self._lock = threading.Lock()
        self._report_lock = threading.Lock()
        self._queue: queue.SimpleQueue[tuple[Any, ...]] = queue.SimpleQueue()
        self._lock_type: Any = threading.Lock

    def _reset(self) -> None:
        self._make_locks()
        self._pending = 0
        self._pending_bytes = 0
        # The events that the app captured since the last batch that Mothtrap took.
        # It includes the pending events and the events that the SDK dropped.
        self._unsent = 0
        self._thread: threading.Thread | None = None
        self._starting_until = 0.0
        # The cause of a thread that did not start. The SDK dropped the events.
        self._no_thread: str | None = None
        # How long the end of the process waited for the send that runs now.
        self._waited = 0.0
        # True at the end of a child process, where the events cannot wait for a batch.
        self.sends_at_once = False
        # The last line: another thread that sees the new pid also sees the new lock.
        self._pid = os.getpid()

    @property
    def pending(self) -> int:
        return self._pending

    @property
    def has_unsent(self) -> bool:
        """True when an event waits, or when the SDK dropped one with no log line."""
        return self._pid == os.getpid() and (self._pending > 0 or self._unsent > 0)

    @property
    def is_paused(self) -> bool:
        return self._state is not None and self._state.is_paused()

    def is_full(self) -> bool:
        """True when the queue takes no more items. It never waits for a lock."""
        return self._pid == os.getpid() and (
            self._pending >= self._max or self._pending_bytes >= self._max_bytes
        )

    def refuse(self, item_type: str) -> None:
        """Counts an item that the full queue did not take."""
        self.count_unsent()
        if self._state is not None:
            self._state.count_dropped(item_type)
        self._logger.debug("The queue of the SDK is full. The SDK dropped the event.")

    def count_unsent(self) -> None:
        """Counts an event that the SDK dropped before the queue."""
        with self._lock:
            self._unsent += 1

    def submit(self, item: Item, size: int) -> bool:
        if self._closed:
            self.count_unsent()
            return False
        if self._pid != os.getpid():
            # A fork that did not call the fork hooks of Python.
            self._reset()
        if self._lock_type is not threading.Lock and not self._is_running():
            # gevent replaced the threads. A native thread from before keeps its queue.
            self._make_locks()
            for part in (self._state, self._transport):
                if isinstance(part, SendState | HttpTransport):
                    part.after_fork()
        with self._lock:
            # An empty queue takes an item of each size.
            full = self._pending >= self._max or (
                self._pending > 0 and self._pending_bytes + size > self._max_bytes
            )
            if not full:
                self._pending += 1
                self._pending_bytes += size
                self._unsent += 1
        if full:
            self.refuse(str(item.get("type")))
            return False
        if not self._ensure_thread():
            self._release(1, size)
            return False
        self._queue.put(("item", item, size))
        return True

    def _is_running(self) -> bool:
        """True when the thread runs, or when another thread starts it now."""
        thread = self._thread
        if thread is None:
            return False
        return thread.is_alive() or time.monotonic() < self._starting_until

    def _release(self, count: int, size: int, taken: int = 0) -> None:
        with self._lock:
            self._pending = max(0, self._pending - count)
            self._pending_bytes = max(0, self._pending_bytes - size)
            if taken:
                # Mothtrap is back. The log already has a line for each older loss.
                self._unsent = self._pending + count - taken

    def flush(self, timeout: float) -> bool:
        """Sends the queued items now. Returns False when the time is over."""
        thread = self._thread
        if self._pending == 0:
            return self._no_thread is None
        if self._pid != os.getpid() or thread is None or not self._is_running():
            return False
        if is_current(thread):
            # A __del__ of the app runs on this thread. It cannot wait for itself.
            return False
        done = threading.Event()
        self._queue.put(("flush", done))
        return done.wait(max(0.0, timeout))

    def flush_before_exit(self, timeout: float) -> bool:
        """``flush()`` for the end of the process.

        A server can call it when it stops, and the exit handler of the SDK calls it again
        after that. All the waits for one send share the time limit.
        """
        started = time.monotonic()
        flushed = self.flush(timeout - self._waited)
        self._waited = 0.0 if flushed else self._waited + time.monotonic() - started
        return flushed

    def close(self, timeout: float) -> bool:
        """Sends the queued items, then stops the thread.

        During an outage pause it does not wait, because the SDK sends nothing.
        The unsent events give one log line: now, at the end of the thread, or at
        the end of the process.

        When the call comes from inside the SDK, for example from a signal
        handler, this thread can hold a lock of the SDK. Then the worker only
        sends the items and stops. The end of the thread writes the line.
        """
        nested = is_busy()
        if self._state is not None:
            self._state.is_closing = True
            if self._state.is_paused():
                timeout = 0.0
        flushed = self.flush_before_exit(timeout)
        self._closed = True
        if self._thread is not None:
            self._queue.put(("stop",))
        if nested:
            return flushed
        work = Work()
        mark = start_work(work)
        try:
            stop = getattr(self._transport, "stop", None)
            if callable(stop):
                stop()
        except Exception:
            pass
        finally:
            end_work(mark)
        if flushed or self._no_thread is not None:
            self.report_unsent()
        return flushed

    def report_unsent(self) -> None:
        """Logs one line with the number of the events that the SDK did not send."""
        if self._pid != os.getpid():
            return
        work = Work()
        mark = start_work(work)
        try:
            # The exit waits here for a line that the background thread writes now.
            if not self._report_lock.acquire(timeout=1.0):
                return
            try:
                with self._lock:
                    count, self._unsent = self._unsent, 0
                if count:
                    self._write_report(count)
            finally:
                self._report_lock.release()
        finally:
            end_work(mark)

    def _write_report(self, count: int) -> None:
        cause = (
            self._no_thread
            or self._failure
            or (self._state.cause if self._state is not None else None)
        )
        endpoint = getattr(self._transport, "endpoint", None)
        target = f" to {_host(endpoint)}" if isinstance(endpoint, str) else ""
        self._logger.error(
            f"The SDK stopped before it sent {_events(count)}{target}. "
            f"The cause is {cause or 'that the send did not end in time'}. "
            "The SDK does not send them later.",
            repeat=True,
        )

    def join(self, timeout: float) -> bool:
        """Waits for the end of the thread of a closed worker."""
        thread = self._thread
        if thread is None or self._pid != os.getpid():
            return True
        if thread.ident is None or is_current(thread):
            # The thread starts now, or a __del__ of the app calls init() on it.
            return False
        thread.join(max(0.0, timeout))
        return not thread.is_alive()

    def _ensure_thread(self) -> bool:
        if self._thread is not None and self._thread.is_alive():
            return True
        thread = threading.Thread(target=self._run, name="mothtrap-worker", daemon=True)
        with self._lock:
            if self._is_running():
                return True
            self._starting_until = time.monotonic() + THREAD_START_SECONDS
            # Before the start, so a close() in that time also stops the new thread.
            self._thread = thread
        # start() waits for the new thread. That thread can run a __del__ of the app
        # before _run(), so this thread must not hold the lock here.
        try:
            thread.start()
        except RuntimeError as error:
            # For example "can't create new thread at interpreter shutdown".
            self._thread = None
            self._no_thread = f"that the SDK cannot start its thread: {error}"
            text = f"The SDK cannot start its thread, so it sends no events. The cause is: {error}."
            if "shutdown" in str(error):
                self._logger.debug(text)  # The line of the exit tells the loss.
            else:
                self._logger.error(text)
            return False
        finally:
            self._starting_until = 0.0
        self._no_thread = None
        return True

    def _run(self) -> None:
        # The mark stays for the life of the thread. The collector can run a __del__
        # of the app here, and a capture in it waits for a lock that this thread has.
        work = Work()
        start_work(work)
        own_queue, get_ident = self._queue, threading.get_ident
        if self._serve(own_queue) and get_ident is threading.get_ident:
            return
        # The end of a thread fails when gevent replaced the threads after its start, and
        # in a child that gevent made with a copy of this greenlet. So it does not end.
        while True:
            own_queue.get()

    def _serve(self, own_queue: queue.SimpleQueue[tuple[Any, ...]]) -> bool:
        """Sends the items until the stop. False when the queue is of a parent process."""
        batch: list[Item] = []
        size = 0
        first = 0.0
        while True:
            wait = 0.0 if self.sends_at_once else WORKER_MAX_SECONDS
            timeout = None if not batch else max(0.0, first + wait - time.monotonic())
            try:
                message = own_queue.get(timeout=timeout)
            except queue.Empty:
                message = ("flush", None)
            if own_queue is not self._queue:
                return False
            kind = message[0]
            if kind == "item":
                if self._state is not None and self._state.is_paused():
                    # The item waited while a send failed. The SDK drops it, so it
                    # never sends old items after the pause.
                    self._state.count_dropped(str(message[1].get("type")))
                    self._release(1, message[2])
                    self._logger.lost("an outage pause")
                    continue
                if not batch:
                    first = time.monotonic()
                batch.append(message[1])
                size += message[2]
                if len(batch) >= WORKER_MAX_ITEMS or size >= WORKER_MAX_BYTES:
                    self._send(batch, size)
                    batch, size = [], 0
            elif kind == "flush":
                self._send(batch, size)
                batch, size = [], 0
                if message[1] is not None:
                    message[1].set()
            else:
                self._send(batch, size)
                self.report_unsent()
                return True

    def _send(self, batch: list[Item], size: int) -> None:
        if not batch:
            return
        taken = 0
        try:
            results = self._transport.send(batch, self._sdk())
            taken = len(batch) if self._state is None else _taken(results)
            self._failure = None
        except Exception as error:
            self._failure = "an error of the transport"
            self._logger.failure("The transport", error)
        finally:
            self._release(len(batch), size, taken)
            self._waited = 0.0


# All the workers of the process, for the log line at the exit.
_workers: weakref.WeakSet[BackgroundWorker] = weakref.WeakSet()


def _report_all() -> None:
    try:
        for worker in list(_workers):
            worker.report_unsent()
    except (KeyboardInterrupt, SystemExit):
        pass  # A signal handler of the app raised it here. The process ends already.


# The exit handler of api.py is registered later, so Python calls it first. It waits
# for the last sends. This one tells what is left.
atexit.register(_report_all)


def _taken(results: list[SendResult]) -> int:
    """The number of the items that have a final answer of Mothtrap."""
    return sum(len(result.ids) for result in results or () if result.is_final)


def _events(count: int) -> str:
    return "1 event" if count == 1 else f"{count} events"


def _chunks(items: list[Item]) -> list[list[Item]]:
    """Splits the items into batches of 100 items and 5 MiB of JSON or less."""
    chunks: list[list[Item]] = []
    current: list[Item] = []
    size = 0
    for item in items:
        item_size = len(_encode(item))
        if current and (len(current) >= MAX_ITEMS or size + item_size > MAX_BATCH_BYTES):
            chunks.append(current)
            current, size = [], 0
        current.append(item)
        size += item_size
    if current:
        chunks.append(current)
    return chunks


def _encode(value: Any) -> bytes:
    text = json.dumps(value, ensure_ascii=False, separators=(",", ":"), default=str)
    return text.encode("utf-8", "replace")


def _backoff(attempt: int) -> float:
    """Full jitter: a random wait between 0 and 1, 2, 4 ... seconds, at most 60."""
    return random.uniform(0.0, min(60.0, 2.0 ** (attempt - 1)))


def _error_fields(data: dict[str, Any] | None) -> tuple[str | None, str | None]:
    error = data.get("error") if data is not None else None
    if not isinstance(error, dict):
        return None, None
    code = error.get("code")
    message = error.get("message")
    return (
        code if isinstance(code, str) else None,
        message if isinstance(message, str) else None,
    )


def _status(status: int, code: str | None) -> str:
    return f"{status} {code}" if code else str(status)


def _is_from_mothtrap(status: int, code: str | None, data: dict[str, Any] | None) -> bool:
    """Tells an answer of Mothtrap from an answer of a proxy or of another server.

    PROTOCOL.md, section 7. A 2xx needs the result of the batch in its body. A
    3xx never comes from Mothtrap. A refusal needs an error code: with no code,
    it can be a proxy that fails for a short time, so it must not turn the
    client off.
    """
    if status < 300:
        return isinstance((data or {}).get("items"), list)
    if status < 400:
        return False
    return status not in _TURN_OFF_STATUSES or code is not None


def _foreign_answer(status: int, location: str | None) -> str:
    """Tells the cause of a pause for an answer that is not from Mothtrap."""
    if 300 <= status < 400:
        target = _host(location or "") if location else "no address"
        return f"the answer {status}, a redirect to {target}. The SDK does not follow a redirect"
    text = f"the answer {status}, which is not from Mothtrap"
    if status == 404:
        text += ". The server is older than v0.4.0, or the URL is wrong"
    return text


def _host(url: str) -> str:
    """The host of a URL for a log line, with no user info and no control characters."""
    try:
        host = urllib.parse.urlsplit(url).hostname
    except ValueError:
        host = None
    if not host:
        return "the same host" if url.startswith("/") else "an unknown host"
    return "".join(letter for letter in host[:255] if letter.isprintable())


def _rate_limit_header(response: HttpResponse) -> str | None:
    """Reads Mothtrap-Rate-Limits, else the old name Rustybar-Rate-Limits."""
    return response.header("mothtrap-rate-limits") or response.header("rustybar-rate-limits")


def _result(
    response: HttpResponse,
    data: dict[str, Any] | None,
    code: str | None,
    message: str | None,
    ids: list[str],
    attempt: int,
) -> SendResult:
    raw_items = (data or {}).get("items")
    items = (
        [item for item in raw_items if isinstance(item, dict)]
        if isinstance(raw_items, list)
        else []
    )
    project_id = (data or {}).get("project_id")
    protocol = response.header("mothtrap-protocol") or response.header("rustybar-protocol")
    return SendResult(
        response.status,
        code,
        message,
        items,
        project_id if isinstance(project_id, int) else None,
        ids,
        attempt,
        protocol,
        is_final=True,
    )


_KEY_FIX = (
    "Set the key option (MOTHTRAP_KEY) to the server key of the project. "
    "A server key starts with mts_, or with rbs_ for a key from before the rename."
)

_FIXES = {
    "missing_key": _KEY_FIX,
    "malformed_key": _KEY_FIX,
    "invalid_key": "Copy the current server key from the Keys page of the project.",
    "key_disabled": "Turn the key on in the Keys page, or use another key.",
    "key_in_query": "Send the server key in the Authorization header.",
    "server_key_in_browser": "A Python app does not send Origin. Look for a proxy that adds it.",
    "unknown_version": "The server is older than v0.4.0. Upgrade the server.",
}


def _turn_off_message(status: int, code: str | None, message: str | None) -> str:
    fix = _FIXES.get(code or "", "Read the answer of the server.")
    detail = f" ({message})" if message else ""
    return (
        f"The server refused the batch with {_status(status, code)}{detail}. "
        f"The SDK sends nothing more for 10 minutes. {fix}"
    )

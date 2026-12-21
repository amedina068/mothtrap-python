"""Sends batches to POST /api/ingest/v1/batch.

The HTTP transport obeys the answers of PROTOCOL.md, sections 6 and 7: the
retry rules, ``Retry-After``, ``Mothtrap-Rate-Limits``, the split on 413 and
the turn-off state. The background worker collects the items in a bounded
queue and sends them in batches from its own thread, so the app never waits
for the network.
"""

from __future__ import annotations

import email.utils
import gzip
import http.client
import json
import os
import queue
import random
import threading
import time
import urllib.error
import urllib.request
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any, Protocol, runtime_checkable

from mothtrap._logger import SdkLogger
from mothtrap._version import PROTOCOL, SDK_NAME, VERSION
from mothtrap.event import format_time

Item = dict[str, Any]

MAX_ITEMS = 100
MAX_BATCH_BYTES = 5 * 1024 * 1024
GZIP_OVER = 1024
MAX_RESPONSE_BYTES = 64 * 1024
# The total time of the requests and the waits of one batch.
MAX_RETRY_SECONDS = 15.0
TURN_OFF_SECONDS = 600.0
# The longest block of a rate limit or of Retry-After.
MAX_BLOCK_SECONDS = 300.0

WORKER_MAX_ITEMS = 50
WORKER_MAX_BYTES = 1024 * 1024
WORKER_MAX_SECONDS = 5.0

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


@runtime_checkable
class Transport(Protocol):
    """Sends one list of items. The background worker calls it."""

    def send(self, items: list[Item], sdk: dict[str, Any]) -> list[SendResult]: ...


class SendState:
    """The turn-off state and the rate limits of PROTOCOL.md, sections 6 and 7."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._disabled_until = 0.0
        self._disabled_reason: str | None = None
        self._blocks: dict[str, float] = {}
        self.dropped: dict[str, int] = {}

    def disabled_reason(self) -> str | None:
        with self._lock:
            if self._disabled_reason is not None and time.monotonic() < self._disabled_until:
                return self._disabled_reason
            return None

    def disable(self, reason: str, seconds: float = TURN_OFF_SECONDS) -> None:
        with self._lock:
            self._disabled_reason = reason
            self._disabled_until = time.monotonic() + seconds

    def block(self, types: list[str], seconds: float) -> None:
        """Blocks item types for a time. An empty list blocks all types."""
        seconds = max(0.0, min(seconds, MAX_BLOCK_SECONDS))
        until = time.monotonic() + seconds
        with self._lock:
            for item_type in types or ["*"]:
                self._blocks[item_type] = max(self._blocks.get(item_type, 0.0), until)

    def is_blocked(self, item_type: str) -> bool:
        now = time.monotonic()
        with self._lock:
            return self._blocks.get("*", 0.0) > now or self._blocks.get(item_type, 0.0) > now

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
            try:
                seconds = float(parts[0])
            except ValueError:
                continue
            self.block([part for part in parts[1].split(";") if part], seconds)
            applied = True
        return applied


def retry_after(value: str | None) -> float | None:
    """Reads Retry-After: whole seconds, or an HTTP date. At most 300 seconds."""
    if value is None or not value.strip():
        return None
    value = value.strip()
    try:
        seconds = float(value)
    except ValueError:
        try:
            moment = email.utils.parsedate_to_datetime(value)
        except (TypeError, ValueError, IndexError):
            return None
        seconds = moment.timestamp() - time.time()
    return max(0.0, min(seconds, MAX_BLOCK_SECONDS))


class NetworkError(Exception):
    """The request did not get an answer."""


@dataclass
class HttpResponse:
    status: int
    headers: dict[str, str]
    body: bytes

    def header(self, name: str) -> str | None:
        return self.headers.get(name.lower())

    def json(self) -> dict[str, Any] | None:
        try:
            value = json.loads(self.body.decode("utf-8"))
        except (ValueError, UnicodeDecodeError):
            return None
        return value if isinstance(value, dict) else None


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    """Never follows a redirect, so the key never goes to another host."""

    def redirect_request(self, *args: Any, **kwargs: Any) -> None:
        return None


class UrllibClient:
    """The HTTP client of the standard library."""

    def __init__(self) -> None:
        self._opener = urllib.request.build_opener(_NoRedirect())

    def post(self, url: str, headers: dict[str, str], body: bytes, timeout: float) -> HttpResponse:
        request = urllib.request.Request(url, data=body, headers=headers, method="POST")  # noqa: S310
        try:
            with self._opener.open(request, timeout=timeout) as response:
                return HttpResponse(
                    response.status,
                    {name.lower(): value for name, value in response.headers.items()},
                    response.read(MAX_RESPONSE_BYTES),
                )
        except urllib.error.HTTPError as error:
            try:
                data = error.read(MAX_RESPONSE_BYTES)
            except Exception:
                data = b""
            headers = {name.lower(): value for name, value in (error.headers or {}).items()}
            return HttpResponse(error.code, headers, data)
        except (OSError, http.client.HTTPException, ValueError) as error:
            raise NetworkError(str(error) or type(error).__name__) from error


class HttpClient(Protocol):
    def post(
        self, url: str, headers: dict[str, str], body: bytes, timeout: float
    ) -> HttpResponse: ...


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
        state: SendState | None = None,
        http: HttpClient | None = None,
        sleep: Callable[[float], None] | None = None,
    ) -> None:
        self._endpoint = url.rstrip("/") + "/api/ingest/v1/batch"
        self._key = key
        self._logger = logger
        self._timeout = timeout
        self._max_retries = max_retries
        self._max_retry_wait = max_retry_wait
        self._compress = compress
        self.state = state or SendState()
        self._http: HttpClient = http or UrllibClient()
        self._stopped = threading.Event()
        self._sleep = sleep or self._wait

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
            if self.state.disabled_reason() is not None:
                return []
            ready = []
            for item in items:
                if self.state.is_blocked(item["type"]):
                    self.state.count_dropped(item["type"])
                    continue
                ready.append(item)
            results: list[SendResult] = []
            for chunk in _chunks(ready):
                if self.state.disabled_reason() is not None:
                    break
                results.extend(self._send_batch(chunk, sdk, can_split=True))
            return results
        except Exception as error:
            self._logger.error(f"The transport failed: {error}")
            return []

    def _send_batch(
        self, items: list[Item], sdk: dict[str, Any], can_split: bool
    ) -> list[SendResult]:
        ids = [str(item.get("id")) for item in items]
        attempt = 0
        spent = 0.0

        def can_wait(wait: float) -> bool:
            return not self._stopped.is_set() and spent + wait <= MAX_RETRY_SECONDS

        while True:
            attempt += 1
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

            started = time.monotonic()
            try:
                response = self._http.post(self._endpoint, headers, body, self._timeout)
            except NetworkError as error:
                spent += time.monotonic() - started
                wait = _backoff(attempt)
                if attempt <= self._max_retries and can_wait(wait):
                    spent += wait
                    self._sleep(wait)
                    continue
                self._logger.error(f"The batch did not reach the server: {error}")
                return [SendResult(None, "network_error", str(error), ids=ids, attempts=attempt)]

            spent += time.monotonic() - started
            data = response.json()
            code, message = _error_fields(data)
            status = response.status

            if status in (202, 422):
                self.state.apply_rate_limit_header(_rate_limit_header(response))
                return [_result(response, data, code, message, ids, attempt)]

            if status == 429:
                header_value = retry_after(response.header("retry-after"))
                wait = 60.0 if header_value is None else header_value
                if not self.state.apply_rate_limit_header(_rate_limit_header(response)):
                    self.state.block([], wait)
                if attempt <= self._max_retries and wait <= self._max_retry_wait and can_wait(wait):
                    spent += wait
                    self._sleep(wait)
                    continue
                self._logger.debug(
                    f"The server answered 429 {code or ''}. The SDK dropped the batch."
                )
                return [
                    SendResult(status, code or "rate_limited", message, ids=ids, attempts=attempt)
                ]

            if status in _RETRY_STATUSES:
                header_wait = retry_after(response.header("retry-after"))
                if header_wait is None:
                    wait = _backoff(attempt)
                else:
                    wait = min(header_wait, self._max_retry_wait)
                if attempt <= self._max_retries and can_wait(wait):
                    spent += wait
                    self._sleep(wait)
                    continue
                self._logger.error(
                    f"The server answered {status} {code or ''}. The SDK dropped the batch."
                )
                return [SendResult(status, code, message, ids=ids, attempts=attempt)]

            if (status == 413 or code == "too_many_items") and can_split and len(items) > 1:
                half = len(items) // 2
                first = SendResult(status, code, message, ids=ids, attempts=attempt)
                return [
                    first,
                    *self._send_batch(items[:half], sdk, can_split=False),
                    *self._send_batch(items[half:], sdk, can_split=False),
                ]

            if status in _TURN_OFF_STATUSES:
                self.state.disable(code or str(status))
                self._logger.error(_turn_off_message(status, code, message))
                return [SendResult(status, code, message, ids=ids, attempts=attempt)]

            if code:
                detail = f" {code}"
            else:
                detail = " with a body that is not JSON" if data is None else ""
            self._logger.error(f"The server answered {status}{detail}. The SDK dropped the batch.")
            return [SendResult(status, code, message, ids=ids, attempts=attempt)]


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
    item, or at a flush (PROTOCOL.md, section 2, "Batching"). When the queue
    is full, it drops the new item and writes a debug log.
    """

    def __init__(
        self,
        transport: Transport,
        sdk: Callable[[], dict[str, Any]],
        logger: SdkLogger,
        max_queue_size: int = 500,
    ) -> None:
        self._transport = transport
        self._sdk = sdk
        self._logger = logger
        self._max = max_queue_size
        self._closed = False
        self._reset()

    def _reset(self) -> None:
        self._pid = os.getpid()
        self._lock = threading.Lock()
        self._queue: queue.SimpleQueue[tuple[Any, ...]] = queue.SimpleQueue()
        self._pending = 0
        self._thread: threading.Thread | None = None

    @property
    def pending(self) -> int:
        return self._pending

    def submit(self, item: Item, size: int) -> bool:
        if self._closed:
            return False
        if self._pid != os.getpid():
            # The process forked. The thread and the queue of the parent are gone.
            self._reset()
        with self._lock:
            if self._pending >= self._max:
                self._logger.debug("The queue of the SDK is full. The SDK dropped the event.")
                return False
            self._pending += 1
        if not self._ensure_thread():
            with self._lock:
                self._pending -= 1
            return False
        self._queue.put(("item", item, size))
        return True

    def flush(self, timeout: float) -> bool:
        """Sends the queued items now. Returns False when the time is over."""
        thread = self._thread
        if self._pid != os.getpid() or thread is None or not thread.is_alive():
            return self._pending == 0
        done = threading.Event()
        self._queue.put(("flush", done))
        return done.wait(max(0.0, timeout))

    def close(self, timeout: float) -> bool:
        flushed = self.flush(timeout)
        self._closed = True
        if self._thread is not None:
            self._queue.put(("stop",))
        stop = getattr(self._transport, "stop", None)
        if callable(stop):
            try:
                stop()
            except Exception:
                pass
        return flushed

    def _ensure_thread(self) -> bool:
        if self._thread is not None and self._thread.is_alive():
            return True
        with self._lock:
            if self._thread is not None and self._thread.is_alive():
                return True
            thread = threading.Thread(target=self._run, name="mothtrap-worker", daemon=True)
            try:
                thread.start()
            except RuntimeError as error:
                # For example "can't create new thread at interpreter shutdown".
                self._logger.debug(f"The SDK cannot start its worker thread: {error}")
                return False
            self._thread = thread
            return True

    def _run(self) -> None:
        batch: list[Item] = []
        size = 0
        first = 0.0
        while True:
            timeout = None if not batch else max(0.0, first + WORKER_MAX_SECONDS - time.monotonic())
            try:
                message = self._queue.get(timeout=timeout)
            except queue.Empty:
                self._send(batch)
                batch, size = [], 0
                continue
            kind = message[0]
            if kind == "item":
                if not batch:
                    first = time.monotonic()
                batch.append(message[1])
                size += message[2]
                if len(batch) >= WORKER_MAX_ITEMS or size >= WORKER_MAX_BYTES:
                    self._send(batch)
                    batch, size = [], 0
            elif kind == "flush":
                self._send(batch)
                batch, size = [], 0
                message[1].set()
            else:
                self._send(batch)
                return

    def _send(self, batch: list[Item]) -> None:
        if not batch:
            return
        try:
            self._transport.send(batch, self._sdk())
        except Exception as error:
            self._logger.error(f"The transport failed: {error}")
        finally:
            with self._lock:
                self._pending = max(0, self._pending - len(batch))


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
    if code in _FIXES:
        fix = _FIXES[code]
    elif code is None and status == 404:
        fix = "The server is older than v0.4.0, or the URL is wrong."
    else:
        fix = "Read the answer of the server."
    detail = f" ({message})" if message else ""
    return (
        f"The server refused the batch with {status} {code or ''}{detail}. "
        f"The SDK sends nothing more for 10 minutes. {fix}"
    )

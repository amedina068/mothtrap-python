"""Tests of the HTTP transport, the send state and the background worker."""

from __future__ import annotations

import email.utils
import gzip
import json
import os
import threading
import time
from collections.abc import Iterator
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any

import pytest

from mothtrap._http import HttpResponse, NetworkError, UrllibClient
from mothtrap._logger import SdkLogger
from mothtrap.transport import (
    MAX_FOREIGN_WAIT_SECONDS,
    BackgroundWorker,
    HttpTransport,
    MemoryTransport,
    SendResult,
    SendState,
    _chunks,
    retry_after,
)

from .conftest import SERVER_KEY

SDK = {"name": "mothtrap.python", "version": "0.1.0"}


def item(number: int = 1, size: int = 10) -> dict[str, Any]:
    data = {"level": "error", "message": {"formatted": "x" * size}}
    return {"type": "event", "id": f"00000000-0000-4000-8000-{number:012d}", "data": data}


def headers_of(values: dict[str, str]) -> dict[str, str]:
    return {name.lower().replace("_", "-"): value for name, value in values.items()}


def accepted(**headers: str) -> HttpResponse:
    body = {"protocol": "1.2", "project_id": 12, "accepted": 1, "items": [{"status": "accepted"}]}
    found = headers_of(headers)
    found.setdefault("mothtrap-protocol", "1.2")
    return HttpResponse(202, found, json.dumps(body).encode())


def error(status: int, code: str | None = None, **headers: str) -> HttpResponse:
    if code:
        body = json.dumps({"error": {"code": code, "message": "Text."}}).encode()
    else:
        body = b"<html>"
    return HttpResponse(status, headers_of(headers), body)


class FakeHttp:
    """Answers with the next response of the list. A NetworkError raises."""

    def __init__(self, *answers: HttpResponse | NetworkError) -> None:
        self.answers = list(answers)
        self.requests: list[tuple[str, dict[str, str], bytes]] = []

    def post(self, url: str, headers: dict[str, str], body: bytes, timeout: float) -> HttpResponse:
        self.requests.append((url, headers, body))
        answer = self.answers.pop(0) if self.answers else accepted()
        if isinstance(answer, NetworkError):
            raise answer
        return answer

    def batch(self, index: int) -> dict[str, Any]:
        _, headers, body = self.requests[index]
        if headers.get("Content-Encoding") == "gzip":
            body = gzip.decompress(body)
        value: dict[str, Any] = json.loads(body)
        return value


class Recorder:
    def __init__(self) -> None:
        self.errors: list[str] = []
        self.waits: list[float] = []

    def logger(self) -> SdkLogger:
        return SdkLogger(self.errors.append)

    def sleep(self, seconds: float) -> None:
        self.waits.append(seconds)


def transport(http: FakeHttp, recorder: Recorder, **options: Any) -> HttpTransport:
    return HttpTransport(
        "https://errors.example.com/",
        SERVER_KEY,
        recorder.logger(),
        http=http,
        sleep=recorder.sleep,
        **options,
    )


def quiet() -> SdkLogger:
    return SdkLogger(lambda text: None)


def test_a_batch_has_the_protocol_headers_and_body() -> None:
    http = FakeHttp()
    [result] = transport(http, Recorder()).send([item()], SDK)
    assert result.status == 202
    assert result.project_id == 12
    assert result.protocol == "1.2"
    assert result.items == [{"status": "accepted"}]
    url, headers, _ = http.requests[0]
    assert url == "https://errors.example.com/api/ingest/v1/batch"
    assert headers["Authorization"] == "Bearer " + SERVER_KEY
    assert headers["Mothtrap-Protocol"] == "1.3"
    assert headers["User-Agent"] == "mothtrap.python/0.1.0"
    assert "Content-Encoding" not in headers
    batch = http.batch(0)
    assert batch["sdk"] == SDK
    assert batch["items"] == [item()]
    assert batch["sent_at"].endswith("Z")


def test_a_large_body_is_gzip() -> None:
    http = FakeHttp()
    transport(http, Recorder()).send([item(size=4000)], SDK)
    assert http.requests[0][1]["Content-Encoding"] == "gzip"
    assert http.batch(0)["items"][0]["data"]["message"]["formatted"] == "x" * 4000


def test_compress_can_be_off() -> None:
    http = FakeHttp()
    transport(http, Recorder(), compress=False).send([item(size=4000)], SDK)
    assert "Content-Encoding" not in http.requests[0][1]


def test_a_network_error_retries_with_the_same_ids() -> None:
    http = FakeHttp(NetworkError("refused"), NetworkError("refused"))
    recorder = Recorder()
    [result] = transport(http, recorder).send([item()], SDK)
    assert result.status == 202
    assert result.attempts == 3
    assert len(recorder.waits) == 2
    assert recorder.waits[0] <= 1.0
    assert recorder.waits[1] <= 2.0
    assert http.batch(0)["items"] == http.batch(2)["items"]


def test_the_retries_stop_after_three() -> None:
    http = FakeHttp(*[error(503, "cannot_store") for _ in range(5)])
    recorder = Recorder()
    [result] = transport(http, recorder).send([item()], SDK)
    assert result.status == 503
    assert len(http.requests) == 4
    assert recorder.errors == [
        "[mothtrap] The send to errors.example.com failed. "
        "The cause is the answer 503 cannot_store. The SDK drops all events for 60 seconds."
    ]


def test_a_network_error_that_stays_is_logged() -> None:
    http = FakeHttp(*[NetworkError("refused") for _ in range(5)])
    recorder = Recorder()
    [result] = transport(http, recorder, max_retries=1).send([item()], SDK)
    assert result.status is None
    assert result.code == "network_error"
    assert recorder.errors == [
        "[mothtrap] The send to errors.example.com failed. "
        "The cause is a network error (refused). The SDK drops all events for 60 seconds."
    ]


def test_a_5xx_with_retry_after_waits_for_it() -> None:
    http = FakeHttp(error(500, "internal_error", retry_after="2"))
    recorder = Recorder()
    transport(http, recorder).send([item()], SDK)
    assert recorder.waits == [2.0]


def test_a_429_waits_for_a_short_retry_after() -> None:
    limits = "1::key:rate_limited"
    http = FakeHttp(error(429, "rate_limited", retry_after="1", mothtrap_rate_limits=limits))
    recorder = Recorder()
    results = transport(http, recorder).send([item()], SDK)
    assert recorder.waits == [1.0]
    assert results[0].status == 202


def test_a_429_with_a_long_retry_after_blocks_the_events() -> None:
    http = FakeHttp(error(429, "rate_limited", retry_after="30"))
    recorder = Recorder()
    sender = transport(http, recorder)
    [result] = sender.send([item()], SDK)
    assert result.code == "rate_limited"
    assert recorder.waits == []
    assert sender.state.is_blocked("event")
    assert sender.send([item(2)], SDK) == []
    assert sender.state.dropped == {"event": 1}
    assert len(http.requests) == 1


def test_a_429_with_no_retry_after_blocks_for_60_seconds() -> None:
    sender = transport(FakeHttp(error(429)), Recorder())
    sender.send([item()], SDK)
    assert sender.state.is_blocked("deploy")


@pytest.mark.parametrize("name", ["mothtrap_rate_limits", "rustybar_rate_limits"])
def test_unsupported_types_block_with_the_new_or_the_old_header(name: str) -> None:
    limits = {name: "86400:event:server:unsupported"}
    sender = transport(FakeHttp(error(422, "no_item_accepted", **limits)), Recorder())
    [result] = sender.send([item()], SDK)
    assert result.status == 422
    assert sender.state.is_blocked("event")
    assert not sender.state.is_blocked("deploy")


def test_a_413_splits_the_batch_one_time() -> None:
    http = FakeHttp(error(413, "body_too_large"), error(413, "body_too_large"), accepted())
    results = transport(http, Recorder()).send([item(1), item(2), item(3), item(4)], SDK)
    assert [result.status for result in results] == [413, 413, 202]
    assert [len(http.batch(index)["items"]) for index in range(3)] == [4, 2, 2]


def test_a_turn_off_status_stops_the_client_and_logs_one_error() -> None:
    http = FakeHttp(error(403, "key_disabled"))
    recorder = Recorder()
    sender = transport(http, recorder)
    sender.send([item()], SDK)
    assert sender.state.disabled_reason() == "key_disabled"
    assert sender.send([item(2)], SDK) == []
    assert len(http.requests) == 1
    assert len(recorder.errors) == 1
    assert "Turn the key on in the Keys page" in recorder.errors[0]


@pytest.mark.parametrize(
    ("answer", "text"),
    [
        (error(404), "older than v0.4.0, or the URL is wrong"),
        (error(401, "missing_key"), "MOTHTRAP_KEY"),
        (error(405, "method_not_allowed"), "Read the answer of the server"),
    ],
)
def test_turn_off_messages(answer: HttpResponse, text: str) -> None:
    recorder = Recorder()
    transport(FakeHttp(answer), recorder).send([item()], SDK)
    assert text in recorder.errors[0]


def test_an_answer_that_is_not_json_drops_the_batch() -> None:
    recorder = Recorder()
    answer = HttpResponse(200, {}, b"<html>")
    [result] = transport(FakeHttp(answer), recorder).send([item()], SDK)
    assert result.status == 200
    assert recorder.errors == [
        "[mothtrap] The send to errors.example.com failed. "
        "The cause is the answer 200, which is not from Mothtrap. "
        "The SDK drops all events for 60 seconds."
    ]


def test_a_400_drops_the_batch() -> None:
    recorder = Recorder()
    transport(FakeHttp(error(400, "invalid_batch")), recorder).send([item()], SDK)
    assert recorder.errors == [
        "[mothtrap] The server answered 400 invalid_batch. The SDK dropped the batch."
    ]


def test_stop_ends_the_waits() -> None:
    http = FakeHttp(*[error(503, "cannot_store") for _ in range(5)])
    sender = HttpTransport("https://errors.example.com", SERVER_KEY, quiet(), http=http)
    sender.stop()
    started = time.monotonic()
    sender.send([item()], SDK)
    assert time.monotonic() - started < 1.0
    assert len(http.requests) == 1


def test_the_transport_never_raises() -> None:
    class Exploding:
        def post(
            self, url: str, headers: dict[str, str], body: bytes, timeout: float
        ) -> HttpResponse:
            raise RuntimeError("bug")

    recorder = Recorder()
    sender = HttpTransport(
        "https://errors.example.com", SERVER_KEY, recorder.logger(), http=Exploding()
    )
    assert sender.send([item()], SDK) == []
    assert recorder.errors == ["[mothtrap] The transport failed: bug"]


def test_chunks_obey_the_item_limit() -> None:
    chunks = _chunks([item(number) for number in range(250)])
    assert [len(chunk) for chunk in chunks] == [100, 100, 50]


def test_retry_after_values() -> None:
    assert retry_after(None) is None
    assert retry_after(" ") is None
    assert retry_after("3") == 3.0
    # With no Mothtrap error code, 1 hour is the limit.
    assert retry_after("99999") == MAX_FOREIGN_WAIT_SECONDS == 3600
    assert retry_after("99999", "rate_limited") == 99999
    for bad in ("-5", "1.5", "nan", "inf", "1e3", "\u0663", "soon"):
        assert retry_after(bad) is None, bad
    assert retry_after("soon") is None
    future = email.utils.formatdate(time.time() + 20, usegmt=True)
    value = retry_after(future)
    assert value is not None
    assert 15 <= value <= 21


def test_the_rate_limit_header_parser() -> None:
    state = SendState()
    assert not state.apply_rate_limit_header(None)
    assert not state.apply_rate_limit_header("bad, x:y:z")
    assert state.apply_rate_limit_header("10:check_in;feedback:server:unsupported, 5::key")
    assert state.is_blocked("check_in")
    assert state.is_blocked("event")


def test_the_state_turns_off_for_a_time() -> None:
    state = SendState()
    state.disable("invalid_key", seconds=0.0)
    assert state.disabled_reason() is None
    state.disable("invalid_key")
    assert state.disabled_reason() == "invalid_key"


# The background worker


def test_the_worker_sends_one_batch_at_a_flush() -> None:
    memory = MemoryTransport()
    worker = BackgroundWorker(memory, lambda: SDK, quiet())
    for number in range(3):
        assert worker.submit(item(number), 10)
    assert worker.flush(5.0)
    assert len(memory.batches) == 1
    assert len(memory.batches[0][0]) == 3
    assert worker.pending == 0
    assert worker.close(1.0)
    assert not worker.submit(item(), 10)


def test_the_worker_sends_at_50_items() -> None:
    memory = MemoryTransport()
    worker = BackgroundWorker(memory, lambda: SDK, quiet(), max_queue_size=500)
    for number in range(120):
        worker.submit(item(number), 10)
    assert worker.flush(5.0)
    assert [len(items) for items, _ in memory.batches] == [50, 50, 20]
    memory.clear()
    assert memory.batches == []


def test_the_worker_drops_an_item_when_the_queue_is_full() -> None:
    gate = threading.Event()

    class Slow:
        def send(self, items: list[dict[str, Any]], sdk: dict[str, Any]) -> list[SendResult]:
            gate.wait(5)
            return []

    messages: list[str] = []
    logger = SdkLogger(messages.append, debug=True)
    worker = BackgroundWorker(Slow(), lambda: SDK, logger, max_queue_size=2)
    assert worker.submit(item(1), 10)
    assert worker.submit(item(2), 10)
    assert not worker.submit(item(3), 10)
    assert messages == ["[mothtrap] The queue of the SDK is full. The SDK dropped the event."]
    gate.set()
    assert worker.close(5.0)


def test_a_flush_that_takes_too_long_returns_false() -> None:
    gate = threading.Event()

    class Slow:
        def send(self, items: list[dict[str, Any]], sdk: dict[str, Any]) -> list[SendResult]:
            gate.wait(5)
            return []

    worker = BackgroundWorker(Slow(), lambda: SDK, quiet())
    worker.submit(item(), 10)
    started = time.monotonic()
    assert not worker.flush(0.2)
    assert time.monotonic() - started < 1.0
    gate.set()


def test_a_flush_with_no_thread_is_true() -> None:
    worker = BackgroundWorker(MemoryTransport(), lambda: SDK, quiet())
    assert worker.flush(0.1)
    assert worker.close(0.1)


def test_the_worker_sends_after_five_seconds(monkeypatch: pytest.MonkeyPatch) -> None:
    import mothtrap.transport as module

    monkeypatch.setattr(module, "WORKER_MAX_SECONDS", 0.05)
    memory = MemoryTransport()
    worker = BackgroundWorker(memory, lambda: SDK, quiet())
    worker.submit(item(), 10)
    deadline = time.monotonic() + 3
    while not memory.batches and time.monotonic() < deadline:
        time.sleep(0.01)
    assert len(memory.batches) == 1
    worker.close(1.0)


def test_the_worker_starts_again_after_a_fork(monkeypatch: pytest.MonkeyPatch) -> None:
    memory = MemoryTransport()
    worker = BackgroundWorker(memory, lambda: SDK, quiet())
    worker.submit(item(1), 10)
    assert worker.flush(2.0)
    real_pid = os.getpid()
    monkeypatch.setattr(os, "getpid", lambda: real_pid + 1)
    assert worker.submit(item(2), 10)
    assert worker.flush(2.0)
    assert len(memory.batches) == 2


# The urllib client against a local HTTP server


class Handler(BaseHTTPRequestHandler):
    status = 202
    location = ""

    def do_POST(self) -> None:
        length = int(self.headers.get("Content-Length", "0"))
        self.rfile.read(length)
        self.send_response(self.status)
        self.send_header("Mothtrap-Protocol", "1.2")
        if self.location:
            self.send_header("Location", self.location)
        self.send_header("Content-Type", "application/json")
        self.end_headers()
        self.wfile.write(b'{"accepted": 1}')

    def log_message(self, format: str, *args: Any) -> None:
        pass


@pytest.fixture
def server() -> Iterator[ThreadingHTTPServer]:
    httpd = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=httpd.serve_forever, daemon=True)
    thread.start()
    yield httpd
    httpd.shutdown()
    httpd.server_close()
    Handler.status = 202
    Handler.location = ""


def test_the_urllib_client_reads_the_answer(server: ThreadingHTTPServer) -> None:
    url = f"http://127.0.0.1:{server.server_port}/api/ingest/v1/batch"
    response = UrllibClient().post(url, {"Content-Type": "application/json"}, b"{}", 5.0)
    assert response.status == 202
    assert response.header("Mothtrap-Protocol") == "1.2"
    assert response.json() == {"accepted": 1}


def test_the_urllib_client_follows_no_redirect(server: ThreadingHTTPServer) -> None:
    url = f"http://127.0.0.1:{server.server_port}/api/ingest/v1/batch"
    Handler.status = 307
    Handler.location = "https://elsewhere.example/steal"
    assert UrllibClient().post(url, {}, b"{}", 5.0).status == 307
    Handler.status = 503
    assert UrllibClient().post(url, {}, b"{}", 5.0).status == 503


def test_the_urllib_client_raises_a_network_error() -> None:
    with pytest.raises(NetworkError):
        UrllibClient().post("http://127.0.0.1:9/api/ingest/v1/batch", {}, b"{}", 1.0)


def test_http_response_json_of_a_list_is_none() -> None:
    assert HttpResponse(202, {}, b"[1]").json() is None

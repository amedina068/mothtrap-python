"""Tests of the excepthook, logging, WSGI, ASGI, Starlette, FastAPI and Flask integrations."""

from __future__ import annotations

import asyncio
import io
import json
import logging
import subprocess
import sys
import threading
from collections.abc import Callable, Iterable, Iterator
from pathlib import Path
from typing import Any

import pytest

import mothtrap
from mothtrap.integrations import excepthook
from mothtrap.integrations.asgi import MothtrapASGIMiddleware
from mothtrap.integrations.logging import MothtrapHandler
from mothtrap.integrations.wsgi import MothtrapWSGIMiddleware

from .conftest import ROOT, events, only_event

# The excepthook integration


def raise_in_thread() -> None:
    raise KeyError("other thread")


def test_init_installs_the_hooks_and_the_hooks_call_the_old_hooks(
    memory: mothtrap.MemoryTransport, monkeypatch: pytest.MonkeyPatch
) -> None:
    called: list[str] = []
    monkeypatch.setattr(sys, "excepthook", lambda *args: called.append("sys"))
    monkeypatch.setattr(threading, "excepthook", lambda args: called.append("thread"))
    client = mothtrap.init(transport=memory)
    assert sys.excepthook is excepthook._sys_hook
    assert "excepthook" in client.sdk()["integrations"]
    try:
        raise ValueError("main thread")
    except ValueError as error:
        sys.excepthook(ValueError, error, error.__traceback__)
    thread = threading.Thread(target=raise_in_thread)
    thread.start()
    thread.join()
    sys.excepthook(KeyboardInterrupt, KeyboardInterrupt(), None)
    found = events(memory)
    assert [event["exceptions"][0]["mechanism"] for event in found] == [
        {"type": "excepthook", "handled": False},
        {"type": "threading", "handled": False},
    ]
    assert called == ["sys", "thread", "sys"]
    excepthook.uninstall()
    assert sys.excepthook is not excepthook._sys_hook


def test_register_error_handlers_false_keeps_the_hooks(memory: mothtrap.MemoryTransport) -> None:
    before = sys.excepthook
    mothtrap.init(transport=memory, register_error_handlers=False)
    assert sys.excepthook is before


PRINT_TRANSPORT = (
    "import mothtrap\n"
    "class Print:\n"
    "    def send(self, items, sdk):\n"
    "        for item in items:\n"
    "            data = item['data']\n"
    "            print('SENT', data.get('exceptions', [{}])[0].get('mechanism'))\n"
    "        return []\n"
    "mothtrap.init(transport=Print())\n"
)


def run_script(tmp_path: Path, body: str) -> subprocess.CompletedProcess[str]:
    script = tmp_path / "app.py"
    script.write_text(PRINT_TRANSPORT + body)
    return subprocess.run(
        [sys.executable, str(script)], capture_output=True, text=True, timeout=60, cwd=ROOT
    )


def test_an_uncaught_exception_in_a_script_sends_one_event(tmp_path: Path) -> None:
    result = run_script(tmp_path, "raise RuntimeError('boom')\n")
    assert result.returncode == 1
    assert result.stdout.count("SENT") == 1
    assert "SENT {'type': 'excepthook', 'handled': False}" in result.stdout
    assert "RuntimeError: boom" in result.stderr


def test_atexit_sends_the_queued_events(tmp_path: Path) -> None:
    result = run_script(
        tmp_path, "mothtrap.capture_message('one')\nmothtrap.capture_message('two')\n"
    )
    assert result.returncode == 0
    assert result.stdout.count("SENT None") == 2


# The logging integration


@pytest.fixture
def log(memory: mothtrap.MemoryTransport) -> Iterator[logging.Logger]:
    mothtrap.init(
        transport=memory,
        register_error_handlers=False,
        logging_breadcrumb_level=logging.INFO,
        logging_event_level=logging.ERROR,
    )
    logger = logging.getLogger("tests.app")
    logger.setLevel(logging.DEBUG)
    yield logger
    logger.setLevel(logging.NOTSET)


def test_records_become_breadcrumbs_and_events(
    log: logging.Logger, memory: mothtrap.MemoryTransport
) -> None:
    log.debug("not kept")
    log.info("Cart %s loaded", 7)
    log.warning("Slow query")
    log.error("Order %s failed", 42)
    event = only_event(memory)
    assert event["level"] == "error"
    assert event["logger"] == "tests.app"
    assert event["message"] == {
        "formatted": "Order 42 failed",
        "template": "Order %s failed",
        "params": [42],
    }
    assert [(crumb["message"], crumb["level"]) for crumb in event["breadcrumbs"]] == [
        ("Cart 7 loaded", "info"),
        ("Slow query", "warning"),
    ]
    assert event["breadcrumbs"][0]["category"] == "tests.app"


def test_a_record_with_exc_info_sends_the_exception(
    log: logging.Logger, memory: mothtrap.MemoryTransport
) -> None:
    try:
        raise ValueError("bad value")
    except ValueError:
        log.exception("Import of %s failed", "file.csv")
    event = only_event(memory)
    assert event["exceptions"][0]["type"] == "ValueError"
    assert event["exceptions"][0]["mechanism"] == {"type": "logging", "handled": True}
    assert event["message"]["formatted"] == "Import of file.csv failed"
    assert event["message"]["template"] == "Import of %s failed"


def test_a_logged_exception_that_the_sdk_captured_sends_nothing_more(
    log: logging.Logger, memory: mothtrap.MemoryTransport
) -> None:
    try:
        raise ValueError("once")
    except ValueError as error:
        mothtrap.capture_exception(error)
        log.exception("Failed")
    assert len(events(memory)) == 1


def test_the_records_of_the_sdk_and_broken_records(
    log: logging.Logger, memory: mothtrap.MemoryTransport
) -> None:
    logging.getLogger("mothtrap").error("an SDK problem")
    # A record with bad arguments goes straight to the handler: the capture
    # handler of pytest raises on it.
    handler = MothtrapHandler(event_level=logging.ERROR)
    record = logging.makeLogRecord(
        {"name": "tests.app", "msg": "Bad %d format", "args": ("text",), "levelno": logging.ERROR}
    )
    handler.emit(record)
    log.critical({"a": 1})
    found = events(memory)
    assert [event["message"]["formatted"] for event in found] == ["Bad %d format", "{'a': 1}"]
    assert found[1]["level"] == "critical"


def test_the_logging_integration_can_be_off(memory: mothtrap.MemoryTransport) -> None:
    client = mothtrap.init(
        transport=memory,
        register_error_handlers=False,
        logging_breadcrumb_level=None,
        logging_event_level=None,
    )
    assert "integrations" not in client.sdk()
    handlers = logging.getLogger().handlers
    assert not any(isinstance(handler, MothtrapHandler) for handler in handlers)


def test_a_handler_by_hand_with_no_client_does_nothing() -> None:
    handler = MothtrapHandler(breadcrumb_level=None, event_level=None)
    assert handler.level > logging.CRITICAL
    handler.emit(logging.makeLogRecord({"msg": "x", "levelno": logging.ERROR}))


# The WSGI middleware

BODY = b'{"email":"ana@example.com","password":"hunter2"}'


def wsgi_environ(**values: Any) -> dict[str, Any]:
    environ: dict[str, Any] = {
        "REQUEST_METHOD": "POST",
        "PATH_INFO": "/checkout/77",
        "QUERY_STRING": "coupon=summer&token=abc&tag=a&tag=b",
        "SERVER_NAME": "shop.example.com",
        "SERVER_PORT": "8080",
        "wsgi.url_scheme": "http",
        "REMOTE_ADDR": "10.0.0.9",
        "HTTP_AUTHORIZATION": "Bearer secret-auth-token",
        "HTTP_COOKIE": "session=session-secret-cookie",
        "HTTP_ACCEPT": "text/html",
        "HTTP_X_FORWARDED_FOR": "203.0.113.5",
        "HTTP_TRACEPARENT": "00-0af7651916cd43dd8448eb211c80319c-b7ad6b7169203331-01",
        "CONTENT_TYPE": "application/json",
        "CONTENT_LENGTH": str(len(BODY)),
        "wsgi.input": io.BytesIO(BODY),
    }
    environ.update(values)
    return environ


def no_start(*args: Any) -> None:
    pass


def failing_app(environ: dict[str, Any], start_response: Callable[..., Any]) -> Iterable[bytes]:
    mothtrap.add_breadcrumb("inside the request")
    raise RuntimeError("view failed")


def test_wsgi_captures_with_the_request_data(sdk: mothtrap.MemoryTransport) -> None:
    app = MothtrapWSGIMiddleware(failing_app)
    with pytest.raises(RuntimeError):
        app(wsgi_environ(), no_start)
    event = only_event(sdk)
    request = event["request"]
    assert request["method"] == "POST"
    assert request["url"] == "http://shop.example.com:8080/checkout/77"
    assert request["query"] == {"coupon": "summer", "token": "[Filtered]", "tag": ["a", "b"]}
    assert request["headers"] == {
        "Accept": "text/html",
        "Content-Type": "application/json",
        "Content-Length": str(len(BODY)),
    }
    assert request["body_omitted"] == "policy"
    assert "user" not in event
    assert event["trace"] == {
        "trace_id": "0af7651916cd43dd8448eb211c80319c",
        "parent_span_id": "b7ad6b7169203331",
    }
    assert event["exceptions"][0]["mechanism"] == {"type": "wsgi", "handled": False}
    assert [crumb["message"] for crumb in event["breadcrumbs"]] == ["inside the request"]


def test_wsgi_body_and_ip_with_the_options(memory: mothtrap.MemoryTransport) -> None:
    mothtrap.init(
        transport=memory, request_body="small", send_user_ip=True, register_error_handlers=False
    )
    seen: list[bytes] = []

    def app(environ: dict[str, Any], start_response: Callable[..., Any]) -> Iterable[bytes]:
        seen.append(environ["wsgi.input"].read())
        raise RuntimeError("view failed")

    with pytest.raises(RuntimeError):
        MothtrapWSGIMiddleware(app)(wsgi_environ(), no_start)
    event = only_event(memory)
    assert seen == [BODY]
    assert event["request"]["body"] == {"email": "ana@example.com", "password": "[Filtered]"}
    assert event["request"]["headers"]["X-Forwarded-For"] == "203.0.113.5"
    assert event["user"] == {"ip_address": "10.0.0.9"}


@pytest.mark.parametrize(
    ("values", "omitted"),
    [
        ({"CONTENT_TYPE": "multipart/form-data; boundary=x"}, "binary"),
        ({"CONTENT_TYPE": "application/octet-stream"}, "binary"),
        ({"CONTENT_LENGTH": str(200 * 1024)}, "too_large"),
        ({"CONTENT_LENGTH": ""}, "not_read"),
    ],
)
def test_wsgi_body_policy_reasons(
    memory: mothtrap.MemoryTransport, values: dict[str, Any], omitted: str
) -> None:
    mothtrap.init(transport=memory, request_body="always", register_error_handlers=False)
    with pytest.raises(RuntimeError):
        MothtrapWSGIMiddleware(failing_app)(wsgi_environ(**values), no_start)
    assert only_event(memory)["request"]["body_omitted"] == omitted


def test_wsgi_form_body(memory: mothtrap.MemoryTransport) -> None:
    mothtrap.init(transport=memory, request_body="always", register_error_handlers=False)
    body = b"name=Ana&password=hunter2"
    environ = wsgi_environ(
        CONTENT_TYPE="application/x-www-form-urlencoded",
        CONTENT_LENGTH=str(len(body)),
        HTTP_HOST="shop.example.com",
    )
    environ["wsgi.input"] = io.BytesIO(body)
    with pytest.raises(RuntimeError):
        MothtrapWSGIMiddleware(failing_app)(environ, no_start)
    request = only_event(memory)["request"]
    assert request["body"] == {"name": "Ana", "password": "[Filtered]"}
    assert request["url"] == "http://shop.example.com/checkout/77"


def test_wsgi_requests_do_not_share_the_scope(sdk: mothtrap.MemoryTransport) -> None:
    def app(environ: dict[str, Any], start_response: Callable[..., Any]) -> Iterable[bytes]:
        if environ["PATH_INFO"] == "/first":
            mothtrap.set_user({"id": 1})
            mothtrap.add_breadcrumb("first request")
            start_response("200 OK", [])
            return [b"ok"]
        raise RuntimeError("second failed")

    middleware = MothtrapWSGIMiddleware(app)
    assert list(middleware(wsgi_environ(PATH_INFO="/first"), no_start)) == [b"ok"]
    with pytest.raises(RuntimeError):
        middleware(wsgi_environ(PATH_INFO="/second"), no_start)
    event = only_event(sdk)
    assert "user" not in event
    assert "breadcrumbs" not in event


def test_wsgi_captures_an_error_of_the_response_iterator(sdk: mothtrap.MemoryTransport) -> None:
    class Body:
        closed = False

        def __iter__(self) -> Iterator[bytes]:
            yield b"part"
            raise RuntimeError("stream failed")

        def close(self) -> None:
            self.closed = True

    body = Body()

    def app(environ: dict[str, Any], start_response: Callable[..., Any]) -> Iterable[bytes]:
        mothtrap.set_tag("request", "streaming")
        return body

    result = MothtrapWSGIMiddleware(app)(wsgi_environ(), no_start)
    with pytest.raises(RuntimeError):
        list(result)
    result.close()  # type: ignore[attr-defined]
    assert body.closed
    event = only_event(sdk)
    assert event["tags"] == {"request": "streaming"}
    assert event["request"]["method"] == "POST"


def test_wsgi_does_not_capture_a_system_exit(sdk: mothtrap.MemoryTransport) -> None:
    def app(environ: dict[str, Any], start_response: Callable[..., Any]) -> Iterable[bytes]:
        raise SystemExit(0)

    with pytest.raises(SystemExit):
        MothtrapWSGIMiddleware(app)(wsgi_environ(), no_start)
    assert events(sdk) == []


# The ASGI middleware, Starlette and FastAPI


def test_starlette_captures_with_the_route_and_the_body(memory: mothtrap.MemoryTransport) -> None:
    pytest.importorskip("starlette")
    from starlette.applications import Starlette
    from starlette.requests import Request
    from starlette.responses import PlainTextResponse
    from starlette.routing import Route
    from starlette.testclient import TestClient

    mothtrap.init(transport=memory, request_body="always", register_error_handlers=False)

    async def item(request: Request) -> PlainTextResponse:
        await request.body()
        mothtrap.add_breadcrumb("inside the view")
        raise RuntimeError("item failed")

    async def ok(request: Request) -> PlainTextResponse:
        mothtrap.set_user({"id": "first"})
        return PlainTextResponse("ok")

    routes = [Route("/items/{item_id}", item, methods=["POST"]), Route("/ok", ok)]
    app = Starlette(routes=routes)
    app.add_middleware(MothtrapASGIMiddleware)
    client = TestClient(app, raise_server_exceptions=False)
    assert client.get("/ok").status_code == 200
    response = client.post(
        "/items/7?page=2",
        content=json.dumps({"password": "hunter2", "name": "Ana"}),
        headers={"Content-Type": "application/json", "Authorization": "Bearer x"},
    )
    assert response.status_code == 500
    event = only_event(memory)
    assert event["transaction"] == "POST /items/{item_id}"
    assert event["request"]["url"] == "http://testserver/items/7"
    assert event["request"]["query"] == {"page": "2"}
    assert event["request"]["body"] == {"password": "[Filtered]", "name": "Ana"}
    assert "Authorization" not in event["request"]["headers"]
    assert "user" not in event
    assert [crumb["message"] for crumb in event["breadcrumbs"]] == ["inside the view"]
    assert event["exceptions"][0]["mechanism"] == {"type": "asgi", "handled": False}


def test_fastapi_through_the_asgi_middleware(sdk: mothtrap.MemoryTransport) -> None:
    pytest.importorskip("fastapi")
    from fastapi import FastAPI, HTTPException
    from fastapi.testclient import TestClient

    app = FastAPI()

    @app.get("/orders/{order_id}")
    async def order(order_id: int) -> dict[str, int]:
        if order_id == 404:
            raise HTTPException(status_code=404)
        raise ValueError(f"order {order_id} failed")

    app.add_middleware(MothtrapASGIMiddleware)
    client = TestClient(app, raise_server_exceptions=False)
    assert client.get("/orders/404").status_code == 404
    assert client.get("/orders/5").status_code == 500
    event = only_event(sdk)
    assert event["transaction"] == "GET /orders/{order_id}"
    assert event["exceptions"][0]["message"] == "order 5 failed"


def receiver(chunks: list[bytes]) -> Callable[[], Any]:
    messages = [
        {"type": "http.request", "body": chunk, "more_body": index < len(chunks) - 1}
        for index, chunk in enumerate(chunks)
    ]

    async def receive() -> dict[str, Any]:
        return messages.pop(0) if messages else {"type": "http.disconnect"}

    return receive


async def ignore(message: Any) -> None:
    pass


def http_scope(path: str) -> dict[str, Any]:
    return {
        "type": "http",
        "method": "POST",
        "path": path,
        "root_path": "/api",
        "scheme": "https",
        "query_string": b"",
        "headers": [(b"content-type", b"application/json"), (b"accept", b"a"), (b"accept", b"b")],
        "server": ("api.example.com", 8443),
        "client": ("10.0.0.1", 5000),
    }


def test_asgi_body_reasons_and_other_scope_types(memory: mothtrap.MemoryTransport) -> None:
    mothtrap.init(transport=memory, request_body="small", register_error_handlers=False)
    calls: list[str] = []

    async def app(scope: Any, receive: Any, send: Any) -> None:
        calls.append(scope["type"])
        if scope["type"] == "http":
            if scope["path"] == "/read":
                while (await receive()).get("more_body"):
                    pass
            raise RuntimeError(scope["path"])

    middleware = MothtrapASGIMiddleware(app)
    big = b"x" * (20 * 1024)

    async def main() -> None:
        await middleware({"type": "lifespan"}, receiver([b""]), ignore)
        for path, chunks in (("/read", [big[:5000], big[5000:]]), ("/unread", [b"{}"])):
            with pytest.raises(RuntimeError):
                await middleware(http_scope(path), receiver(chunks), ignore)

    asyncio.run(main())
    first, second = events(memory)
    assert first["request"]["url"] == "https://api.example.com:8443/api/read"
    assert first["request"]["headers"]["Accept"] == "a, b"
    assert first["request"]["body_omitted"] == "too_large"
    assert second["request"]["body_omitted"] == "not_read"
    assert calls == ["lifespan", "http", "http"]


# The Flask integration


def test_flask_captures_with_the_rule(sdk: mothtrap.MemoryTransport) -> None:
    pytest.importorskip("flask")
    from flask import Flask

    from mothtrap.integrations.flask import init_app

    app = Flask(__name__)

    @app.post("/orders/<int:order_id>")
    def order(order_id: int) -> str:
        mothtrap.add_breadcrumb("in the view")
        raise RuntimeError(f"order {order_id} failed")

    @app.get("/ok")
    def ok() -> str:
        mothtrap.set_user({"id": 1})
        return "ok"

    assert init_app(app) is app
    assert init_app(app) is app
    client = app.test_client()
    assert client.get("/ok").status_code == 200
    response = client.post("/orders/9?x=1", json={"password": "hunter2"})
    assert response.status_code == 500
    event = only_event(sdk)
    assert event["transaction"] == "POST /orders/<int:order_id>"
    assert event["exceptions"][0]["mechanism"] == {"type": "flask", "handled": False}
    assert event["request"]["url"] == "http://localhost/orders/9"
    assert event["request"]["query"] == {"x": "1"}
    assert "user" not in event
    assert [crumb["message"] for crumb in event["breadcrumbs"]] == ["in the view"]
    active = mothtrap.get_client()
    assert active is not None
    assert "flask" in active.sdk()["integrations"]

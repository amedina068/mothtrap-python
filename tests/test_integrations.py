"""Tests of the excepthook, logging, WSGI, ASGI, Starlette, FastAPI and Flask integrations."""

from __future__ import annotations

import asyncio
import dataclasses
import io
import json
import logging
import logging.config
import subprocess
import sys
import threading
from collections.abc import Callable, Iterable, Iterator
from pathlib import Path
from typing import Any
from wsgiref.util import FileWrapper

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
    assert event["user"] == {"ip_address": "10.0.0.9"}
    assert event["trace"] == {
        "trace_id": "0af7651916cd43dd8448eb211c80319c",
        "parent_span_id": "b7ad6b7169203331",
    }
    assert event["exceptions"][0]["mechanism"] == {"type": "wsgi", "handled": False}
    assert [crumb["message"] for crumb in event["breadcrumbs"]] == ["inside the request"]


def test_wsgi_body_and_ip_with_the_options(memory: mothtrap.MemoryTransport) -> None:
    mothtrap.init(transport=memory, request_body="small", register_error_handlers=False)
    seen: list[bytes] = []

    def app(environ: dict[str, Any], start_response: Callable[..., Any]) -> Iterable[bytes]:
        seen.append(environ["wsgi.input"].read())
        raise RuntimeError("view failed")

    with pytest.raises(RuntimeError):
        MothtrapWSGIMiddleware(app)(wsgi_environ(), no_start)
    event = only_event(memory)
    assert seen == [BODY]
    assert event["request"]["body"] == {"email": "ana@example.com", "password": "[Filtered]"}
    assert "X-Forwarded-For" not in event["request"]["headers"]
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
    assert event["user"] == {"ip_address": "10.0.0.9"}
    assert "breadcrumbs" not in event


def test_parallel_requests_of_asgi_never_mix_users(sdk: mothtrap.MemoryTransport) -> None:
    pytest.importorskip("starlette")

    async def app(scope: Any, receive: Any, send: Any) -> None:
        name = scope["path"].strip("/")
        if name != "none":
            mothtrap.set_user({"id": name, "email": f"{name}@example.com"})
        await asyncio.sleep(0.01)
        if name == "out":
            mothtrap.set_user(None)
        mothtrap.capture_message(name)
        await asyncio.gather(*(child(f"{name} task {number}") for number in range(2)))

    async def child(text: str) -> None:
        await asyncio.sleep(0.005)
        mothtrap.capture_message(text)

    middleware: Any = MothtrapASGIMiddleware(app)

    async def request(name: str) -> None:
        await middleware(
            {"type": "http", "method": "GET", "path": f"/{name}", "headers": []}, None, None
        )

    async def main() -> None:
        await asyncio.gather(*(request(name) for name in ("ana", "none", "eva", "out") * 3))

    asyncio.run(main())
    found = events(sdk)
    assert len(found) == 36
    for event in found:
        name = event["message"]["formatted"].split()[0]
        user = {"id": name, "email": f"{name}@example.com"} if name in ("ana", "eva") else None
        assert event.get("user") == user


def test_flask_login_gives_the_id_of_the_loaded_user(memory: mothtrap.MemoryTransport) -> None:
    pytest.importorskip("flask")
    from flask import Flask, g

    from mothtrap.integrations.flask import init_app

    class Account:
        def __init__(self, number: int) -> None:
            self.id = number
            self.email = f"{number}@example.com"
            self.password = "hunter2"

        @property
        def name(self) -> str:
            raise AssertionError("The SDK ran the code of the app.")

    app = Flask(__name__)
    init_app(app)

    @app.get("/<kind>/<int:number>")
    def view(kind: str, number: int) -> str:
        # Flask-Login keeps the loaded user here.
        if kind != "nobody":
            g._login_user = Account(number)
        if kind == "chosen":
            mothtrap.set_user({"id": "mine", "plan": "pro"})
        if kind == "removed":
            mothtrap.set_user(None)
        raise RuntimeError("x")

    def users(**options: Any) -> list[Any]:
        memory.clear()
        mothtrap.init(
            transport=memory, register_error_handlers=False, send_user_ip=False, **options
        )
        for path in ("/found/7", "/nobody/8", "/chosen/9", "/removed/10"):
            app.test_client().get(path)
        return [event.get("user") for event in events(memory)]

    chosen = {"id": "mine", "data": {"plan": "pro"}}
    assert users() == [{"id": "7"}, None, chosen, None]
    allowed = users(send_user_email=True, send_user_name=True)
    assert allowed == [{"id": "7", "email": "7@example.com"}, None, chosen, None]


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


def test_wsgi_keeps_a_result_that_runs_no_code_of_the_app(sdk: mothtrap.MemoryTransport) -> None:
    """The server sends a file with sendfile, or sets Content-Length, from the object."""

    def call(result: Any, environ: dict[str, Any]) -> Any:
        return MothtrapWSGIMiddleware(lambda environ, start: result)(environ, no_start)

    class Lines(list[bytes]):
        pass

    environ = wsgi_environ(**{"wsgi.file_wrapper": FileWrapper})
    for result in ([b"one"], (b"one",), FileWrapper(io.BytesIO(b"one"))):
        assert call(result, environ) is result
    lines = Lines([b"one"])
    assert call(lines, environ) is not lines
    wrapper = FileWrapper(io.BytesIO(b"one"))
    assert call(wrapper, wsgi_environ()) is not wrapper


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


def asgi_client(app: Any, **options: Any) -> Any:
    from starlette.testclient import TestClient

    return TestClient(app, raise_server_exceptions=False, **options)


def test_the_transaction_has_the_prefixes_of_routers_and_mounts(
    sdk: mothtrap.MemoryTransport,
) -> None:
    pytest.importorskip("fastapi")
    from fastapi import APIRouter, FastAPI

    router = APIRouter(prefix="/users")
    app, mounted = FastAPI(), FastAPI()

    @router.get("/{uid}")
    async def user(uid: int) -> None:
        raise ValueError("user")

    @mounted.get("/items/{item}")
    async def item(item: str) -> None:
        raise ValueError("item")

    app.include_router(router, prefix="/api/v1")
    app.mount("/shops/{shop}", mounted)
    app.add_middleware(MothtrapASGIMiddleware)
    client = asgi_client(app)
    client.get("/api/v1/users/5")
    client.get("/shops/shops/items/5")
    # The prefix of a proxy is not a part of the route.
    asgi_client(app, root_path="/proxy").get("/api/v1/users/6")
    assert [event["transaction"] for event in events(sdk)] == [
        "GET /api/v1/users/{uid}",
        "GET /shops/{shop}/items/{item}",
        "GET /api/v1/users/{uid}",
    ]


def test_a_mount_never_puts_a_value_of_the_url_in_the_transaction(
    sdk: mothtrap.MemoryTransport,
) -> None:
    pytest.importorskip("starlette")
    from starlette.applications import Starlette
    from starlette.requests import Request
    from starlette.routing import Host, Mount, Route

    async def fails(request: Request) -> None:
        raise ValueError("one")

    def inner(path: str) -> list[Any]:
        return [Route(path, fails)]

    async def raises(scope: Any, receive: Any, send: Any) -> None:
        raise ValueError("one")

    twice = Starlette(routes=inner("/x"))
    hidden = Starlette(routes=inner("/x"))
    app = Starlette(
        routes=[
            Mount("/reset/{token}", routes=inner("/{token_kind}")),
            Mount("/u/{id}", routes=inner("/items/{id}")),
            Mount("/n/{n:int}", routes=inner("/x")),
            Mount("/f/{p:path}/z", routes=inner("/x")),
            Mount("/a/{a}", routes=[Mount("/b/{b}", routes=inner("/x"))]),
            Mount("/first/{one}", app=twice),
            Mount("/second/{two}", app=twice),
            Mount("/wrapped/{key}", app=lambda *args: hidden(*args)),
            Mount("/raw/{key}", app=raises),
            Host("{shop}.example.com", app=Starlette(routes=inner("/host"))),
        ]
    )
    app.add_middleware(MothtrapASGIMiddleware)
    client = asgi_client(app)
    found = {}
    for url in (
        "/reset/secret/email",
        "/u/secret/items/5",
        "/n/007/x",
        "/f/secret/private/z/x",
        "/a/secret/b/secret/x",
        "/first/secret/x",
        "/second/secret/x",
        "/wrapped/secret/x",
        "/raw/secret/x",
        "http://secret.example.com/host",
    ):
        client.get(url)
        found[url] = events(sdk)[-1]["transaction"]
    assert found == {
        "/reset/secret/email": "GET /reset/{token}/{token_kind}",
        "/u/secret/items/5": "GET /u/{id}/items/{id}",
        "/n/007/x": "GET /n/{n:int}/x",
        "/f/secret/private/z/x": "GET /f/{p:path}/z/x",
        "/a/secret/b/secret/x": "GET /a/{a}/b/{b}/x",
        # The place of the app is not certain.
        "/first/secret/x": "GET /x",
        "/second/secret/x": "GET /x",
        "/wrapped/secret/x": "GET /x",
        "/raw/secret/x": "GET /raw/{key}",
        "http://secret.example.com/host": "GET /host",
    }


def test_a_mount_in_a_router_with_a_prefix(sdk: mothtrap.MemoryTransport) -> None:
    pytest.importorskip("fastapi")
    from fastapi import APIRouter, FastAPI

    inner = FastAPI()
    inner_router = APIRouter(prefix="/items")

    @inner_router.get("/{item}")
    async def item(item: str) -> None:
        raise ValueError("item")

    inner.include_router(inner_router)
    outer, router = FastAPI(), APIRouter()
    router.mount("/shops/{shop}", inner)
    outer.include_router(router, prefix="/api")
    outer.mount("/direct/{shop}", FastAPI(routes=inner.routes))
    outer.add_middleware(MothtrapASGIMiddleware)
    client = asgi_client(outer)
    client.get("/api/shops/secret/items/5")
    client.get("/direct/secret/items/5")
    for event in events(sdk):
        assert "secret" not in event["transaction"]
        assert event["transaction"].endswith("/items/{item}")
        assert event["transaction"] != "GET /shops/{shop}/items/{item}"


def test_the_end_of_a_connection_is_not_an_error(sdk: mothtrap.MemoryTransport) -> None:
    pytest.importorskip("starlette")
    from starlette.requests import ClientDisconnect
    from starlette.websockets import WebSocketDisconnect

    ends = [asyncio.CancelledError(), GeneratorExit(), ClientDisconnect(), WebSocketDisconnect()]

    async def one(error: BaseException) -> None:
        async def app(scope: Any, receive: Any, send: Any) -> None:
            raise error

        with pytest.raises(type(error)):
            await MothtrapASGIMiddleware(app)(http_scope("/"), receiver([]), ignore)

    for error in ends:
        coroutine = one(error)
        with pytest.raises(StopIteration):
            coroutine.send(None)
    assert events(sdk) == []


def test_an_error_handler_with_the_status_500_sends_the_error(
    sdk: mothtrap.MemoryTransport,
) -> None:
    pytest.importorskip("starlette")
    from starlette.applications import Starlette
    from starlette.requests import Request
    from starlette.responses import JSONResponse
    from starlette.routing import Route

    async def fails(request: Request) -> JSONResponse:
        raise KeyError("shop") if request.path_params["kind"] == "known" else ValueError("other")

    async def answer(request: Request, error: Exception) -> JSONResponse:
        return JSONResponse({}, 404 if request.query_params else 500)

    app = MothtrapASGIMiddleware(
        Starlette(routes=[Route("/{kind}", fails)], exception_handlers={KeyError: answer})
    )
    client = asgi_client(app)
    assert client.get("/known").status_code == 500
    assert client.get("/known?expected=1").status_code == 404
    assert client.get("/other").status_code == 500
    known, other = events(sdk)
    assert known["transaction"] == "GET /{kind}"
    assert known["exceptions"][0]["mechanism"] == {"type": "asgi", "handled": True}
    assert known["exceptions"][0]["frames"][0]["function"].endswith("fails")
    # The error handler of Starlette for all errors raises the error again.
    assert other["exceptions"][0]["mechanism"] == {"type": "asgi", "handled": False}


@pytest.mark.parametrize("wrapped", [True, False])
def test_an_unhandled_error_is_never_handled_first(wrapped: bool) -> None:
    """Starlette answers 500 and then raises the error again. The answer can be slow."""
    pytest.importorskip("starlette")
    from starlette.applications import Starlette
    from starlette.requests import Request
    from starlette.routing import Route

    sent: list[str] = []

    class Copies:
        def send(self, items: Any, sdk: Any) -> list[Any]:
            sent.extend(json.dumps(item["data"]) for item in items)
            return []

    mothtrap.init(transport=Copies(), register_error_handlers=False)

    async def fails(request: Request) -> None:
        raise ValueError("one")

    inner: Any = Starlette(routes=[Route("/", fails)])
    if not wrapped:
        inner.add_middleware(MothtrapASGIMiddleware)
    app = MothtrapASGIMiddleware(inner) if wrapped else inner

    async def send(message: Any) -> None:
        # The batch leaves in the middle of the answer.
        await asyncio.to_thread(mothtrap.flush)

    async def main() -> None:
        scope = {**http_scope("/"), "method": "GET", "root_path": ""}
        with pytest.raises(ValueError, match="one"):
            await app(scope, receiver([]), send)

    asyncio.run(main())
    mothtrap.flush()
    [event] = [json.loads(text) for text in sent]
    [found] = event["exceptions"]
    assert found["mechanism"] == {"type": "asgi", "handled": False}


@pytest.mark.parametrize("chain", ["from", "context", "none"])
def test_a_logged_cause_and_its_http_exception_send_one_event(
    memory: mothtrap.MemoryTransport, chain: str
) -> None:
    pytest.importorskip("fastapi")
    from fastapi import FastAPI, HTTPException

    mothtrap.init(
        transport=memory, logging_event_level=logging.ERROR, register_error_handlers=False
    )
    app = FastAPI()
    shared = KeyError("database")

    @app.get("/{log}")
    def view(log: int) -> None:
        try:
            raise shared
        except KeyError as error:
            if log:
                logging.getLogger("tests.shop").exception("no database")
            if chain == "from":
                raise HTTPException(500) from error
            if chain == "none":
                raise HTTPException(500) from None
            raise HTTPException(500)  # noqa: B904

    app.add_middleware(MothtrapASGIMiddleware)
    client = asgi_client(app)
    assert client.get("/1").status_code == 500
    assert only_event(memory)["exceptions"][0]["type"] == "KeyError"
    # The mark of an older request does not hide a new failure.
    assert client.get("/0").status_code == 500
    assert events(memory)[1]["exceptions"][0]["type"] == "HTTPException"


@dataclasses.dataclass(frozen=True)
class FrozenError(Exception):
    code: int = 1


class HostileError(Exception):
    """Its class code fails when the SDK reads or writes the traceback or the cause."""

    def __getattribute__(self, name: str) -> Any:
        if name in ("__traceback__", "__cause__", "__context__", "__class__"):
            raise RuntimeError(name)
        return super().__getattribute__(name)

    def __setattr__(self, name: str, value: Any) -> None:
        raise RuntimeError(name)


def answers_500(error: BaseException, seen: list[Any], later: BaseException | None = None) -> Any:
    async def fails() -> None:
        raise error

    async def app(scope: Any, receive: Any, send: Any) -> None:
        try:
            await fails()
        except BaseException:
            seen.append(sys.exc_info()[2])
            await send({"type": "http.response.start", "status": 500})
        if later is not None:
            raise later

    return MothtrapASGIMiddleware(app)


async def one_request(app: Any) -> None:
    await app(http_scope("/"), receiver([]), ignore)


def test_a_frozen_exception_with_the_answer_500_stays_in_the_middleware(
    sdk: mothtrap.MemoryTransport,
) -> None:
    error = FrozenError()
    seen: list[Any] = []
    asyncio.run(one_request(answers_500(error, seen)))
    [found] = only_event(sdk)["exceptions"]
    assert found["type"].endswith("FrozenError")
    assert found["frames"][0]["function"].endswith("fails")
    # The app gets its exception back with the traceback that it had.
    assert error.__traceback__ is seen[0]


@pytest.mark.parametrize("fault", ["was_cause_captured", "capture_exception", "class"])
def test_no_fault_after_the_answer_500_leaves_the_middleware(
    sdk: mothtrap.MemoryTransport, monkeypatch: pytest.MonkeyPatch, fault: str
) -> None:
    def fails(*args: Any, **options: Any) -> None:
        raise RuntimeError("a fault of the SDK")

    if fault != "class":
        monkeypatch.setattr(mothtrap.Client, fault, fails)
    error = HostileError() if fault == "class" else FrozenError()
    # The exception that the app raises after its answer is still the one that leaves.
    for later in (None, FrozenError(2)):
        # Not pytest.raises(): pytest cannot print a HostileError.
        left: list[Any] = [None]
        try:
            asyncio.run(one_request(answers_500(error, [], later)))
        except Exception as raised:
            left = [type(raised).__name__, raised is later]
        assert left == ([None] if later is None else ["FrozenError", True])


def test_a_strange_mounted_app_does_not_remove_the_transactions(
    sdk: mothtrap.MemoryTransport,
) -> None:
    pytest.importorskip("starlette")
    from starlette.applications import Starlette
    from starlette.requests import Request
    from starlette.routing import Mount, Route

    async def fails(request: Request) -> None:
        raise ValueError("one")

    class Method:
        def routes(self) -> None:
            pass

        async def __call__(self, scope: Any, receive: Any, send: Any) -> None:
            pass

    class Raises(Method):
        @property
        def routes(self) -> Any:
            raise RuntimeError("no routes yet")

    for strange in (Method(), Raises()):
        app = Starlette(routes=[Mount("/odd", app=strange), Route("/items/{item}", fails)])
        app.add_middleware(MothtrapASGIMiddleware)
        asgi_client(app).get("/items/5")
        assert events(sdk)[-1]["transaction"] == "GET /items/{item}"


def test_a_frozen_exception_of_a_wsgi_app_leaves_it_unchanged(
    sdk: mothtrap.MemoryTransport,
) -> None:
    def fails(environ: Any, start_response: Any) -> Any:
        raise FrozenError()

    def later(environ: Any, start_response: Any) -> Iterator[bytes]:
        yield b"a"
        raise FrozenError()

    for app in (fails, later):
        with pytest.raises(FrozenError):
            list(MothtrapWSGIMiddleware(app)({"REQUEST_METHOD": "GET"}, lambda *args: None))
    assert len(events(sdk)) == 2


def test_an_answer_500_inside_an_older_error_sends_nothing(
    sdk: mothtrap.MemoryTransport,
) -> None:
    async def app(scope: Any, receive: Any, send: Any) -> None:
        await send({"type": "http.response.start", "status": 500})

    async def main() -> None:
        try:
            raise KeyError("of the server")
        except KeyError:
            await MothtrapASGIMiddleware(app)(http_scope("/"), receiver([]), ignore)

    asyncio.run(main())
    assert events(sdk) == []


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
    assert event["user"] == {"ip_address": "127.0.0.1"}
    assert [crumb["message"] for crumb in event["breadcrumbs"]] == ["in the view"]
    active = mothtrap.get_client()
    assert active is not None
    assert "flask" in active.sdk()["integrations"]


@pytest.mark.parametrize("name", ["WARNING", "warning", "30", 30])
def test_a_level_can_be_a_name(memory: mothtrap.MemoryTransport, name: Any) -> None:
    """A log configuration in YAML or JSON has only names."""
    mothtrap.init(transport=memory, register_error_handlers=False, logging_breadcrumb_level=None)
    log = logging.getLogger("tests.names")
    logging.config.dictConfig(
        {
            "version": 1,
            "disable_existing_loggers": False,
            "handlers": {
                "mothtrap": {
                    "class": "mothtrap.integrations.logging.MothtrapHandler",
                    "breadcrumb_level": "INFO",
                    "event_level": name,
                }
            },
            "loggers": {"tests.names": {"handlers": ["mothtrap"], "level": "DEBUG"}},
        }
    )
    try:
        log.info("a crumb")
        log.warning("an event")
    finally:
        log.handlers.clear()
    (event,) = events(memory)
    assert event["message"]["formatted"] == "an event"
    assert [crumb["message"] for crumb in event["breadcrumbs"]] == ["a crumb"]


def test_init_takes_a_level_name(memory: mothtrap.MemoryTransport) -> None:
    lines: list[str] = []
    mothtrap.init(
        transport=memory,
        logger=lines.append,
        logging_event_level="ERROR",
        logging_breadcrumb_level="LOUD",
    )
    logging.getLogger("tests.names").error("an event")
    assert len(events(memory)) == 1
    assert lines == [
        "[mothtrap] The level 'LOUD' is not valid. Use a level of the module logging, "
        "for example ERROR. The SDK uses INFO."
    ]

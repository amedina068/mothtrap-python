"""Tests of the user: the secrets in its fields, the id that the SDK finds, a row of a
database, and the user of a child task of an ASGI request."""

from __future__ import annotations

import asyncio
import contextvars
import random
import re
import sqlite3
import threading
import time
from collections.abc import Iterator
from typing import Any

import pytest

import mothtrap
from mothtrap._request import RequestInfo
from mothtrap.integrations.asgi import MothtrapASGIMiddleware
from mothtrap.integrations.flask import _user
from mothtrap.scope import SharedUser
from mothtrap.scrubber import FILTERED, Scrubber

from .conftest import events, only_event

SECRET = "Zq7Tok99xK"
CARD = "4111 1111 1111 1111"
PHONE = "5215512345678"  # These digits pass the check of a card number.

# mothtrap-js and mothtrap-php use the same values.
CREDENTIALS = [
    f"https://{SECRET}@github.com/a.git",
    f"https://{SECRET}!@github.com/a.git",
    f"git+https://{SECRET}@host",
    f"https://admin:{SECRET}@host/a?b=1#c",
    f"admin:{SECRET}@proxy:8080",
    f"admin:{SECRET}!x@proxy.example.com:8080",
    f"mail:{SECRET}@smtp:25",
    f"proxy=admin:{SECRET}@db.internal/x",
    f"//admin:{SECRET}@proxy",
    f"smtp://user@corp.com:{SECRET}@mail",
    f"smtp://user@corp.com:a/{SECRET}@mail",
    f"user@corp.com:{SECRET}@mail.corp.com",
    f"admin:{SECRET}@db.example.com",
    f"admin:{SECRET}@db.example.com.",
    f"admin:{SECRET}@10.0.0.1/x",
    f"admin:{SECRET}@10.0.0.1:5432",
    f"admin:{SECRET}@10.0.0.1.nip.io",
    f"admin:{SECRET}@[2001:db8::1]:80",
    f"admin:{SECRET}@::1",
    f"admin:{SECRET}@localhost",
    f"admin:a@{SECRET}@proxy:8080",
    f"admin:{SECRET}@a@db.example.com",
    f"https://admin:abc@{SECRET}@host",
    f"https://admin:a/{SECRET}@host/x",
    f"https://admin:a/b@{SECRET}@host",
    f"https:\\/\\/{SECRET}@host\\/x",
    f"https%3A%2F%2Fadmin%3A{SECRET}%40host",
    f"https%253A%252F%252Fadmin%253A{SECRET}%2540host",
    f"%FF https%3a%2f%2f{SECRET}%40host%",
    f"/cb?next=https%3A%2F%2Fx.com%2Fr%3Ftoken%3D{SECRET}&a=1",
]
USUAL = [
    "Write to @ana, or read https://medium.com/@ana",
    "http://localhost:3000/@fs/app.js",
    "http://[::1]:8080/a@b",
    "https://x.com/r?next=https://y.com/@ana&q=a%20b",
    "npm:lodash@4.17.21",
    "nginx:1.25@sha256:abcdef",
    "user:42@node1",
    "queue:emails@redis",
    "workspace:utils@1.0.0",
    "workspace:utils@v1.0.0:12:5",
    "dependency:lodash@4.17.21",
    "standup:daily@10:30",
    "//ns:item[@id=1]",
    "//ns:item[contains(@id,1)]/@name",
    "//ns:list/ns:item/@id",
    "https://fonts.googleapis.com/css2?family=Inter:wght@400;700&family=Lora:ital,wght@0,400;1,700",
    "Cannot find C:\\app\\node_modules\\@scope\\x",
    "def run(first:int,@second)",
    "At 10:30@office",
    "100% of %zz and %d",
]
EMAILS = [
    "ana@example.com",
    "Write to ana@example.com, or to eva@example.com.",
    "mailto:ana@example.com",
    "email:ana@example.com,to:eva@example.com",
    "https://x.com?email=ana@example.com",
    "https://x.com/r?email=ana%40example.com",
    # The rule for email addresses also hides these versions in a message.
    "workspace:utils@1.0.0-beta.next",
    "dependency:spring@5.3.1.RELEASE",
]


def start(memory: mothtrap.MemoryTransport, **options: Any) -> mothtrap.Client:
    return mothtrap.init(
        transport=memory, register_error_handlers=False, logging_breadcrumb_level=None, **options
    )


def sent(memory: mothtrap.MemoryTransport, user: Any) -> Any:
    memory.clear()
    mothtrap.set_user(user)
    mothtrap.capture_message("x")
    return only_event(memory).get("user")


# The user info of a URL


@pytest.mark.parametrize("text", CREDENTIALS)
def test_the_user_info_of_a_url_does_not_go_out(text: str, sdk: mothtrap.MemoryTransport) -> None:
    for value in (text, f'see "{text}" now'):
        fields = dict.fromkeys(("id", "username", "email", "name", "ip_address", "site"), value)
        user = sent(sdk, {**fields, "phone": value, "in": [{"a": value}]})
        assert SECRET not in str(user), user
        sdk.clear()
        mothtrap.capture_message(value)
        assert SECRET not in str(only_event(sdk)["message"])
    scrubber = Scrubber()
    for rule in (scrubber.scrub_text, scrubber.scrub_url, scrubber.scrub_body, scrubber.scrub_path):
        assert SECRET not in rule(text)


@pytest.mark.parametrize("text", [*USUAL, *EMAILS])
def test_a_usual_text_and_an_email_address_stay_in_the_user(text: str) -> None:
    scrubber = Scrubber()
    assert scrubber.for_user().scrub_text(text) == text
    assert scrubber.for_user().scrub_name(text) == text
    assert (scrubber.scrub_text(text) == text) is (text in USUAL)


def test_the_host_stays_after_the_user_info() -> None:
    user = Scrubber().for_user()
    assert user.scrub_text(CREDENTIALS[0]) == "https://[Filtered]@github.com/a.git"
    assert user.scrub_text(CREDENTIALS[4]) == "[Filtered]@proxy:8080"
    assert user.scrub_text(CREDENTIALS[9]) == "smtp://[Filtered]@mail"


def test_the_user_info_rule_removes_all_that_the_old_pattern_removed() -> None:
    random.seed(7)
    parts = ["://", "//", ":", "@", "/", "?", "#", "&", "=", "%40", "%3A", " ", '"', "\\", ","]
    parts += [
        "https",
        "8080",
        "[",
        "]",
        "mailto:",
        "b.com",
        "\\/",
        "http://",
        "http://a:",
        "http://",
        "@",
        "@",
    ]
    old = re.compile(r"\b[a-z][a-z0-9+.\-]*://[^\s/:@]*:([^\s/@]+)@", re.IGNORECASE)
    scrubber = Scrubber()
    count = 0
    for _ in range(20_000):
        size = range(random.randint(2, 16))
        words = [random.choice(parts) if random.random() < 0.7 else f"Q{n}w" for n in size]
        text = "".join(words)
        clean = scrubber.scrub_text(text)
        for found in old.findall(text):
            for word in re.findall(r"Q[0-9]+w", found):
                count += 1
                assert word not in clean, text
    assert count > 100


def test_a_long_run_of_a_mark_costs_linear_time() -> None:
    parts = ["a", ":", "@", "/", "//", "%", "%25", "%40", "a:", "a@", "a:b@", "a/", "//a:", "#"]
    parts += ["://a@", "\\", "/\\", ":\\", "?", "[", "1:", "%2F%2Fa%3A", "a:b/@", "a.co@", "]"]
    scrubber = Scrubber()

    def cost(text: str) -> float:
        best = 9.0
        for _ in range(3):
            begin = time.thread_time()
            scrubber.scrub_text(text)
            best = min(best, time.thread_time() - begin)
        return best

    def is_linear(small: str, large: str) -> bool:
        # Linear is 8 times and quadratic is 64 times. 20 ms are for a slow computer. A loaded
        # computer can make one try slow, but quadratic time fails in each try.
        return any(cost(large) < 24 * cost(small) + 0.02 for _ in range(5))

    for part in parts:
        for end in ("", "@", "/@"):
            small, large = (part * (size // len(part)) + end for size in (2_000, 16_000))
            assert is_linear(small, large), (part, end)


# The names of a phone number, and card numbers


@pytest.mark.parametrize(
    "name",
    ["mobile_app", "iphone", "mobile_payment", "phone_webhook", "microphone_config", "phone"],
)
def test_a_name_with_phone_keeps_the_other_rules(name: str, sdk: mothtrap.MemoryTransport) -> None:
    values = [
        '{"password": "hunter2", "a": 1}',
        '["Bearer hunter2.hunter2"]',
        "https://x.example/login?token=hunter2",
        CARD,
        f"card {CARD}",
        f'{{"number": "{CARD}"}}',
    ]
    for value in values:
        user = sent(sdk, {"id": 1, name: value, "data": {name: [value]}, "in": {name: value}})
        assert "hunter2" not in str(user), user
        assert CARD not in str(user), user


def test_only_a_phone_number_in_a_phone_field_can_have_the_digits_of_a_card(
    sdk: mothtrap.MemoryTransport,
) -> None:
    names = ["phone", "phoneNumber", "mobile_phone", "homephone", "cell", "tel2", "phones"]
    names += ["whatsapp", "telefono", "celular", "phone_home", "m\u00f3vil", "telephone"]
    for name in names:
        for value in (PHONE, f"+{PHONE}", "+52 1 (55) 1234-5678", [PHONE]):
            assert sent(sdk, {"id": 1, name: value})["data"] == {name: value}
    amex = "378282246310005"
    for name in ("mobile_payment", "iphone", "mobile_app", "microphone", "note"):
        assert sent(sdk, {"id": 1, name: amex})["data"] == {name: FILTERED}


def test_a_card_number_stays_only_in_id_and_username(sdk: mothtrap.MemoryTransport) -> None:
    names = ("id", "username", "email", "name", "ip_address")
    assert sent(sdk, dict.fromkeys(names, CARD)) == {
        "id": CARD,
        "username": CARD,
        "email": FILTERED,
        "name": FILTERED,
        "ip_address": FILTERED,
    }


# The user that the SDK finds


@pytest.mark.parametrize(
    ("found", "email_option", "is_sent"),
    [
        ("ana@example.com", False, False),
        ("ana@localhost", False, False),
        ("ana%40example.com", False, False),
        ("ana@example.com", True, True),
        ("token=hunter2", True, False),
        ("sk_live_0123456789abcdef0123", False, False),
        (f"admin:{SECRET}@proxy:8080", True, False),
        ("4242424242424242", False, True),
        ("0190a5a0-7c1e-7b0a-9d3e-2f1a5b6c7d8e", False, True),
        (7, False, True),
    ],
)
def test_a_found_id_with_an_email_address_or_a_secret_does_not_go_out(
    memory: mothtrap.MemoryTransport, found: Any, email_option: bool, is_sent: bool
) -> None:
    start(memory, send_user_email=email_option)
    info = RequestInfo(request={"method": "GET"}, user={"id": found})
    mothtrap.get_current_scope().set_request_factory(lambda: info)
    mothtrap.capture_message("x")
    assert only_event(memory).get("user") == ({"id": str(found)} if is_sent else None)


def test_an_email_address_that_the_app_gives_as_the_id_stays(
    sdk: mothtrap.MemoryTransport,
) -> None:
    assert sent(sdk, {"id": "ana@example.com"}) == {"id": "ana@example.com"}


class Column:
    def __init__(self, name: str) -> None:
        self.key = name


class State:
    """The state that SQLAlchemy keeps next to an object. No attribute starts a query."""

    def __init__(self, key: Any, *names: str) -> None:
        self.key = key
        self.mapper = self
        self.primary_key = tuple(Column(name) for name in names)

    def get_property_by_column(self, column: Column) -> Column:
        return column


class Account:
    """A commit removes the values of the object. The read of an attribute starts a query."""

    def __init__(self, **fields: Any) -> None:
        vars(self).update(fields)

    def __getattr__(self, name: str) -> Any:
        raise AssertionError(f"The SDK read {name}.")


@pytest.mark.parametrize(
    ("fields", "found"),
    [
        ({"_sa_instance_state": State((Account, (7,), None), "id")}, {"id": 7}),
        ({"_sa_instance_state": State((Account, (7,), None), "id"), "id": 8}, {"id": 8}),
        ({"_sa_instance_state": State((Account, (7,), None), "code")}, {}),
        ({"_sa_instance_state": State((Account, (7, 1), None), "id", "shop")}, {}),
        ({"_sa_instance_state": State(None, "id")}, {}),
        ({"_sa_instance_state": 1}, {}),
    ],
)
def test_the_id_of_a_flask_user_after_a_commit(fields: Any, found: Any) -> None:
    assert _user({"_login_user": Account(**fields)}) == found


def test_debug_tells_one_time_that_the_flask_user_has_no_plain_id(
    memory: mothtrap.MemoryTransport,
) -> None:
    lines: list[str] = []
    start(memory, debug=True, logger=lines.append)
    for user in (Account(), Account(code=1), Account(code=1)):
        assert _user({"_login_user": user}) == {}
    assert len([line for line in lines if "no plain id" in line]) == 1


# The address of the request


def address_of(memory: mothtrap.MemoryTransport, ip: str | None, user: Any = None) -> Any:
    from mothtrap._request import client_ip

    memory.clear()
    with mothtrap.isolation_scope() as scope:
        info = RequestInfo(request={"method": "GET"}, user=user, ip=client_ip(ip))
        scope.set_request_factory(lambda: info)
        mothtrap.capture_message("x")
    return only_event(memory).get("user")


def test_the_address_of_the_request_goes_out_by_default(
    memory: mothtrap.MemoryTransport,
) -> None:
    start(memory)
    assert address_of(memory, "10.0.0.7") == {"ip_address": "10.0.0.7"}
    assert address_of(memory, "2001:db8::7") == {"ip_address": "2001:db8::7"}
    found = address_of(memory, "10.0.0.7", {"id": 7, "email": "ana@example.com"})
    assert found == {"id": "7", "ip_address": "10.0.0.7"}
    # Starlette gives "testclient", and a Unix socket gives no address.
    for ip in ("testclient", "", "unknown", None):
        assert address_of(memory, ip) is None
    start(memory, send_user_ip=False)
    assert address_of(memory, "10.0.0.7") is None


def test_a_job_has_no_address(sdk: mothtrap.MemoryTransport) -> None:
    mothtrap.capture_message("x")
    assert "user" not in only_event(sdk)


def test_the_address_of_the_app_wins(sdk: mothtrap.MemoryTransport) -> None:
    with mothtrap.isolation_scope() as scope:
        info = RequestInfo(request={"method": "GET"}, ip="10.0.0.7")
        scope.set_request_factory(lambda: info)
        assert sent(sdk, {"id": 1, "ip_address": "1.2.3.4"}) == {
            "id": "1",
            "ip_address": "1.2.3.4",
        }
        assert sent(sdk, {"id": 1}) == {"id": "1", "ip_address": "10.0.0.7"}
        # A logout or a guest: the address belongs to the request, not to the user of the app.
        assert sent(sdk, None) == {"ip_address": "10.0.0.7"}


def test_scrub_fields_can_keep_the_address_out(memory: mothtrap.MemoryTransport) -> None:
    start(memory, scrub_fields=["ip_address"])
    assert address_of(memory, "10.0.0.7") is None
    assert address_of(memory, "10.0.0.7", {"id": 7}) == {"id": "7"}
    assert sent(memory, {"id": 1, "ip_address": "1.2.3.4"}) == {"id": "1"}


def test_x_forwarded_for_goes_out_only_with_its_name(memory: mothtrap.MemoryTransport) -> None:
    from mothtrap._request import filter_headers
    from mothtrap.options import build_options

    headers = {"X-Forwarded-For": "203.0.113.5", "Accept": "a"}
    for value in (True, False):
        assert filter_headers(headers, build_options(send_user_ip=value)) == {"Accept": "a"}
    named = build_options(request_headers=["x-forwarded-for"])
    assert filter_headers(headers, named) == headers


def test_a_guest_a_login_and_a_logout_keep_the_address(sdk: mothtrap.MemoryTransport) -> None:
    flask = pytest.importorskip("flask")
    from mothtrap.integrations.flask import init_app

    app = flask.Flask("shop")
    init_app(app)

    def identify_user() -> None:
        name = flask.request.args.get("user")
        mothtrap.set_user({"id": name} if name else None)

    app.before_request(identify_user)
    app.add_url_rule("/", "home", lambda: mothtrap.capture_message("x") or "ok")
    for query in ("", "?user=7", ""):
        app.test_client().get(f"/{query}")
    guest = {"ip_address": "127.0.0.1"}
    assert [event["user"] for event in events(sdk)] == [guest, {"id": "7", **guest}, guest]


def test_a_task_outside_of_the_request_has_no_data_of_the_request(
    sdk: mothtrap.MemoryTransport,
) -> None:
    async def app(scope: Any, receive: Any, send: Any) -> None:
        async def refresh() -> None:
            mothtrap.capture_message("inside")
            with mothtrap.isolation_scope():
                mothtrap.capture_message("outside")

        mothtrap.set_user({"id": "ana"})
        await asyncio.create_task(refresh())

    run_request(app)
    inside, outside = events(sdk)
    assert inside["user"]["id"] == "ana"
    assert "request" in inside
    assert "user" not in outside
    assert "request" not in outside


def test_a_task_that_runs_after_its_request_has_no_request_data(
    sdk: mothtrap.MemoryTransport,
) -> None:
    async def nothing(*_: Any) -> dict[str, Any]:
        return {}

    async def run() -> None:
        jobs: asyncio.Queue[str] = asyncio.Queue()
        workers: list[Any] = []

        async def consume() -> None:
            while True:
                mothtrap.capture_message(await jobs.get())
                jobs.task_done()

        async def app(scope: Any, receive: Any, send: Any) -> None:
            if not workers:
                mothtrap.set_user({"id": "ana"})
                mothtrap.set_tag("shop", "mx")
                workers.append(asyncio.create_task(consume()))
            jobs.put_nowait(scope["path"])
            await jobs.join()

        for number in (1, 2):
            middleware: Any = MothtrapASGIMiddleware(app)
            await middleware(
                {
                    "type": "http",
                    "method": "GET",
                    "path": f"/{number}",
                    "headers": [],
                    "client": (f"10.0.0.{number}", 1),
                },
                nothing,
                nothing,
            )
        workers[0].cancel()

    asyncio.run(run())
    first, second = events(sdk)
    assert first["user"] == {"id": "ana", "ip_address": "10.0.0.1"}
    assert first["request"]["url"].endswith("/1")
    # The data that the app gave stays. The data of request 1 does not go into the job of request 2.
    assert second["user"] == {"id": "ana"}
    assert second["tags"] == {"shop": "mx"}
    for name in ("request", "transaction", "trace"):
        assert name not in second


@pytest.mark.parametrize("is_bound", [False, True])
def test_a_thread_that_runs_after_its_flask_request(
    sdk: mothtrap.MemoryTransport, is_bound: bool
) -> None:
    flask = pytest.importorskip("flask")
    from mothtrap.integrations.flask import init_app

    app = flask.Flask("shop")
    init_app(app)
    is_over = threading.Event()
    threads = []

    def work() -> None:
        mothtrap.capture_message("inside")
        is_over.wait(5)
        mothtrap.capture_message("late")

    def view() -> str:
        # Python with thread_inherit_context, and gevent, copy the context in this way.
        copied = contextvars.copy_context()
        run = mothtrap.bind_scope(work) if is_bound else lambda: copied.run(work)
        threads.append(threading.Thread(target=run))
        threads[0].start()
        while not events(sdk):
            time.sleep(0.001)
        return "ok"

    app.add_url_rule("/orders", "orders", view)
    app.test_client().get("/orders").close()
    is_over.set()
    threads[0].join()
    inside, late = events(sdk)
    assert inside["user"] == {"ip_address": "127.0.0.1"}
    assert inside["transaction"] == "GET /orders"
    if is_bound:
        # The app asked for the data of the request.
        assert late["user"] == inside["user"]
        assert late["request"] == inside["request"]
        assert late["transaction"] == inside["transaction"]
    else:
        for name in ("user", "request", "transaction"):
            assert name not in late


# A row of a database


def test_a_row_of_sqlite_gives_its_id(sdk: mothtrap.MemoryTransport) -> None:
    database = sqlite3.connect(":memory:")
    database.row_factory = sqlite3.Row
    row = database.execute("select 7 as id, 'x' as password_hash").fetchone()
    other = database.execute("select 7 as code").fetchone()
    database.close()
    assert sent(sdk, row) == {"id": "7"}
    assert sent(sdk, other) is None


# The user of a child task


def fastapi_app(dependency: Any) -> Any:
    fastapi = pytest.importorskip("fastapi")
    app = fastapi.FastAPI(dependencies=[fastapi.Depends(dependency)])

    async def view(user: str) -> None:
        await asyncio.sleep(0.01)
        raise ValueError(user)

    async def outer(request: Any, call_next: Any) -> Any:
        return await call_next(request)

    app.get("/{user}")(view)
    app.middleware("http")(outer)
    app.add_middleware(MothtrapASGIMiddleware)
    return app


def from_path(request: Any) -> None:
    mothtrap.set_user({"id": request.path_params["user"]})


def dependencies() -> Iterator[Any]:
    starlette = pytest.importorskip("starlette.requests")

    async def in_task(request: Any) -> None:
        from_path(request)

    def in_thread(request: Any) -> None:
        from_path(request)

    for function in (in_task, in_thread):
        function.__annotations__["request"] = starlette.Request
        yield function


@pytest.mark.parametrize("index", [0, 1])
def test_a_dependency_behind_an_http_middleware_gives_the_user(
    sdk: mothtrap.MemoryTransport, index: int
) -> None:
    httpx = pytest.importorskip("httpx")
    app = fastapi_app(list(dependencies())[index])

    async def run() -> None:
        transport = httpx.ASGITransport(app=app, raise_app_exceptions=False)
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
            # The requests run at the same time, and each one has its own user.
            await asyncio.gather(*(client.get(f"/{number}") for number in range(20)))

    asyncio.run(run())
    assert mothtrap.flush(5)
    found = [(item["exceptions"][0]["message"], item["user"]["id"]) for item in events(sdk)]
    assert sorted(found) == sorted((str(number), str(number)) for number in range(20))


def run_request(app: Any) -> None:
    async def receive() -> dict[str, Any]:
        return {"type": "http.request", "body": b""}

    async def send(message: Any) -> None:
        pass

    async def run() -> None:
        scope = {"type": "http", "method": "GET", "path": "/", "headers": []}
        await MothtrapASGIMiddleware(app)(scope, receive, send)

    asyncio.run(run())


async def give(user: dict[str, Any] | None) -> None:
    mothtrap.set_user(user)
    await asyncio.sleep(0)
    mothtrap.capture_message(str(user and user.get("id")))


def users(memory: mothtrap.MemoryTransport) -> dict[str, Any]:
    assert mothtrap.flush(5)
    return {item["message"]["formatted"]: item.get("user", {}).get("id") for item in events(memory)}


def test_parallel_requests_keep_their_addresses(sdk: mothtrap.MemoryTransport) -> None:
    async def app(scope: Any, receive: Any, send: Any) -> None:
        await asyncio.sleep(random.random() / 100)
        mothtrap.capture_message(scope["client"][0])

    async def nothing(*_: Any) -> dict[str, Any]:
        return {}

    async def run() -> None:
        base = {"type": "http", "method": "GET", "path": "/", "headers": []}
        app_with_sdk = MothtrapASGIMiddleware(app)
        scopes = [{**base, "client": (f"10.0.0.{number}", 1)} for number in range(30)]
        await asyncio.gather(
            *(app_with_sdk(scope, nothing, nothing) for scope in scopes)  # type: ignore[arg-type]
        )

    asyncio.run(run())
    assert mothtrap.flush(5)
    found = {item["message"]["formatted"]: item["user"]["ip_address"] for item in events(sdk)}
    assert found == {f"10.0.0.{number}": f"10.0.0.{number}" for number in range(30)}


def test_tasks_with_different_users_do_not_mix(sdk: mothtrap.MemoryTransport) -> None:
    async def app(scope: Any, receive: Any, send: Any) -> None:
        await asyncio.gather(give({"id": "a"}), give({"id": "b"}))
        mothtrap.capture_message("after")

    run_request(app)
    # The request cannot know which user is correct.
    assert users(sdk) == {"a": "a", "b": "b", "after": None}


@pytest.mark.parametrize("has_own_scope", [False, True])
def test_a_task_never_has_the_user_of_the_task_next_to_it(
    sdk: mothtrap.MemoryTransport, has_own_scope: bool
) -> None:
    async def app(scope: Any, receive: Any, send: Any) -> None:
        async def bill_bob() -> None:
            mothtrap.set_user({"id": "bob"})
            await asyncio.sleep(0.02)

        async def other_work() -> None:
            await asyncio.sleep(0.01)
            if has_own_scope:
                mothtrap.set_tag("a", "b")
            mothtrap.capture_message("other")

        await asyncio.gather(bill_bob(), other_work())
        mothtrap.capture_message("after")

    run_request(app)
    assert users(sdk) == {"other": None, "after": "bob"}


def test_a_task_with_new_scope_keeps_its_user(sdk: mothtrap.MemoryTransport) -> None:
    async def in_block(user: str) -> None:
        with mothtrap.new_scope():
            await give({"id": user})
            await asyncio.create_task(give({"id": f"{user}-child"}))

    async def app(scope: Any, receive: Any, send: Any) -> None:
        await asyncio.gather(in_block("a"), in_block("b"))
        mothtrap.capture_message("after")

    run_request(app)
    assert users(sdk) == {"a": "a", "b": "b", "a-child": "a-child", "b-child": "b-child"} | {
        "after": None
    }


def test_the_scope_of_the_request_wins(sdk: mothtrap.MemoryTransport) -> None:
    async def app(scope: Any, receive: Any, send: Any) -> None:
        await asyncio.create_task(give({"id": "a"}))
        mothtrap.capture_message("found")
        mothtrap.set_user({"id": "own"})
        mothtrap.capture_message("own user")
        mothtrap.set_user(None)
        mothtrap.capture_message("no user")

    run_request(app)
    assert users(sdk) == {"a": "a", "found": "a", "own user": "own", "no user": None}


def test_a_task_that_removes_the_user_also_removes_it_for_the_request(
    sdk: mothtrap.MemoryTransport,
) -> None:
    async def app(scope: Any, receive: Any, send: Any) -> None:
        await asyncio.create_task(give({"id": "a"}))
        await asyncio.create_task(give(None))
        mothtrap.capture_message("after")

    mothtrap.get_global_scope().set_user({"id": "global"})
    try:
        run_request(app)
        assert users(sdk) == {"a": "a", "None": None, "after": None}
    finally:
        mothtrap.get_global_scope().set_user(None)
        mothtrap.get_global_scope().clear()


def test_a_user_that_the_sdk_cannot_read_removes_the_user_from_before(
    sdk: mothtrap.MemoryTransport,
) -> None:
    class Broken:
        @property
        def id(self) -> int:
            raise RuntimeError("no database")

    async def app(scope: Any, receive: Any, send: Any) -> None:
        async def child() -> None:
            mothtrap.set_user({"id": "a"})
            mothtrap.set_user(Broken())  # type: ignore[arg-type]

        await asyncio.create_task(child())
        mothtrap.capture_message("after")

    run_request(app)
    assert users(sdk) == {"after": None}


def test_a_task_that_runs_after_the_request_has_no_shared_user(
    sdk: mothtrap.MemoryTransport,
) -> None:
    async def app(scope: Any, receive: Any, send: Any) -> None:
        go_on = asyncio.Event()

        async def late() -> None:
            await go_on.wait()
            mothtrap.capture_message("late")

        tasks.append((asyncio.create_task(late()), go_on))
        await asyncio.create_task(give({"id": "a"}))

    tasks: list[Any] = []

    async def run() -> None:
        async def nothing(*_: Any) -> dict[str, Any]:
            return {}

        scope = {"type": "http", "method": "GET", "path": "/", "headers": []}
        await MothtrapASGIMiddleware(app)(scope, nothing, nothing)  # type: ignore[arg-type]
        [(task, go_on)] = tasks
        go_on.set()
        await task

    asyncio.run(run())
    assert users(sdk) == {"a": "a", "late": None}


def test_a_long_connection_keeps_a_small_number_of_writers() -> None:
    shared = SharedUser()
    for number in range(1_000):
        shared.write(object(), {"id": 7, "plan": number})
    assert shared.read() == ({"id": 7, "plan": 999}, False)
    assert len(shared._entries) <= SharedUser.MAX_WRITERS
    for number in range(1_000):
        shared.write(object(), {"id": number})
    assert shared.read() == (None, True)
    assert not shared._entries


def test_a_user_with_no_id_is_not_the_user_of_another_task() -> None:
    shared = SharedUser()
    first, second = object(), object()
    shared.write(first, {"name": "Ana"})
    assert shared.read() == ({"name": "Ana"}, False)
    shared.write(second, {"name": "Eva"})
    assert shared.read() == (None, True)
    shared.close()
    shared.write(first, {"id": 1})
    assert shared.read() == (None, False)

"""Tests that the SDK keeps the data that the app gives: the fields and the notes of an
exception, the data of a log call, and the custom fields of the user."""

from __future__ import annotations

import copy
import http
import ipaddress
import json
import logging
import sys
import time
from pathlib import Path
from typing import Any

import pytest

import mothtrap
from mothtrap._request import RequestInfo
from mothtrap._scrub.source import Budget
from mothtrap.scrubber import FILTERED

from .conftest import events, only_event


def raised(error: BaseException) -> BaseException:
    try:
        raise error
    except BaseException as found:
        return found


def exception_context(memory: mothtrap.MemoryTransport, error: BaseException) -> Any:
    memory.clear()
    mothtrap.capture_exception(raised(error))
    return only_event(memory)["contexts"].get("exception")


def start(memory: mothtrap.MemoryTransport, **options: Any) -> mothtrap.Client:
    options.setdefault("logging_breadcrumb_level", None)
    return mothtrap.init(transport=memory, register_error_handlers=False, **options)


class ApiError(Exception):
    def __init__(self, text: str = "no", **fields: Any) -> None:
        super().__init__(text)
        self.__dict__.update(fields)


# The fields of an exception


def test_the_safe_fields_of_an_exception(sdk: mothtrap.MemoryTransport) -> None:
    fields: dict[str, Any] = {
        "code": "card_declined",
        "status": 402,
        "statusCode": 402,
        "status_code": http.HTTPStatus.PAYMENT_REQUIRED,
        "syscall": "open",
        "sqlstate": "23505",
        "pgcode": True,
        "account": "ana",
    }
    found = exception_context(sdk, ApiError(**fields))
    fields.pop("account")
    assert found == fields
    assert type(found["status_code"]) is int


def test_the_fields_of_python_and_of_a_class(sdk: mothtrap.MemoryTransport) -> None:
    class UniqueViolation(Exception):
        sqlstate = "23505"

    class Slots(Exception):
        __slots__ = ("code", "status")

        def __init__(self) -> None:
            self.code = 7

    assert exception_context(sdk, FileNotFoundError(2, "no file", "x")) == {"errno": 2}
    assert exception_context(sdk, UniqueViolation()) == {"sqlstate": "23505"}
    assert exception_context(sdk, Slots()) == {"code": 7}
    assert exception_context(sdk, ValueError("x")) is None
    assert exception_context(sdk, OSError("x")) is None


def test_only_small_plain_values_are_safe(sdk: mothtrap.MemoryTransport) -> None:
    error = ApiError(
        code="x" * 65, errno=[1], syscall="", status={"a": 1}, status_code=2**70, sqlstate=None
    )
    assert exception_context(sdk, error) is None
    assert exception_context(sdk, ApiError(code="x" * 64)) == {"code": "x" * 64}


def test_no_code_of_the_app_runs(sdk: mothtrap.MemoryTransport) -> None:
    calls: list[str] = []

    class Text(str):
        def __len__(self) -> int:
            calls.append("len")
            return 1

        def __str__(self) -> str:
            calls.append("str")
            return "secret"

    class Hostile(Exception):
        @property
        def code(self) -> str:
            calls.append("property")
            raise RuntimeError

        def __getattr__(self, name: str) -> Any:
            calls.append(name)
            raise RuntimeError

        def __getattribute__(self, name: str) -> Any:
            if name in ("code", "errno", "status", "syscall", "sqlstate"):
                calls.append(name)
            return super().__getattribute__(name)

    error = Hostile("x")
    error.__dict__["status"] = Text("open")
    assert exception_context(sdk, error) == {"status": "open"}
    assert calls == []


def test_the_scrubber_reads_the_fields(memory: mothtrap.MemoryTransport) -> None:
    start(memory)
    assert exception_context(memory, ApiError(code="a@example.com")) == {"code": FILTERED}
    assert exception_context(memory, ApiError(code="4111 1111 1111 1111")) == {"code": FILTERED}
    # A login code of OAuth has this form.
    assert exception_context(memory, ApiError(code="a1" * 20)) == {"code": FILTERED}
    start(memory, scrub_fields=["code"])
    assert exception_context(memory, ApiError(code="E1")) == {"code": FILTERED}


def test_a_context_of_the_app_wins(sdk: mothtrap.MemoryTransport) -> None:
    mothtrap.set_context("exception", {"mine": 1})
    assert exception_context(sdk, ApiError(code=1)) == {"mine": 1}


def test_all_the_own_fields_need_an_option(memory: mothtrap.MemoryTransport) -> None:
    start(memory, send_exception_properties=True)
    loop: dict[str, Any] = {}
    loop["loop"] = loop
    error = ApiError(
        code="E1",
        order={"id": 7, "token": "abc"},
        loop=loop,
        long="x" * 10_000_000,
        _private=1,
        config=1,
        Request=2,
        response=3,
        headers=4,
    )
    found = exception_context(memory, error)
    assert set(found) == {"code", "order", "loop", "long"}
    assert found["order"] == {"id": 7, "token": FILTERED}
    assert len(found["long"]) == 1024
    fields: dict[str, Any] = {f"field{n}": n for n in range(100_000)}
    many = ApiError(**fields)
    started = time.monotonic()
    assert len(exception_context(memory, many)) <= 101
    assert time.monotonic() - started < 1


# The notes


def test_the_notes_go_to_extra(sdk: mothtrap.MemoryTransport) -> None:
    cause = ValueError("line")
    cause.__notes__ = ["file=orders.csv"]  # type: ignore[attr-defined]
    error = KeyError("x")
    if sys.version_info >= (3, 11):
        error.add_note("line 1042")
        error.add_note("password=hunter2")
    else:
        error.__notes__ = ["line 1042", "password=hunter2"]  # type: ignore[attr-defined]
    error.__cause__ = cause
    mothtrap.set_extra("cart", 1)
    mothtrap.capture_exception(raised(error))
    assert only_event(sdk)["extra"] == {
        "cart": 1,
        "notes": ["line 1042", f"password={FILTERED}", "ValueError: file=orders.csv"],
    }


@pytest.mark.parametrize("notes", [None, 7, "text", [], [7, object()], {"a": 1}])
def test_strange_notes_do_no_harm(sdk: mothtrap.MemoryTransport, notes: Any) -> None:
    error = ValueError("x")
    error.__notes__ = notes  # type: ignore[attr-defined]
    mothtrap.capture_exception(raised(error))
    assert "extra" not in only_event(sdk)


def test_the_notes_do_not_replace_the_data_of_the_app(sdk: mothtrap.MemoryTransport) -> None:
    mothtrap.set_extra("notes", "mine")
    error = ValueError("x")
    error.__notes__ = ["a note"]  # type: ignore[attr-defined]
    mothtrap.capture_exception(raised(error))
    assert only_event(sdk)["extra"] == {"notes": "mine", "exception_notes": ["a note"]}


# The log records


@pytest.fixture
def log(memory: mothtrap.MemoryTransport) -> logging.Logger:
    start(memory, logging_event_level=logging.ERROR)
    return logging.getLogger("tests.data")


def test_the_extra_of_a_log_call(memory: mothtrap.MemoryTransport, log: logging.Logger) -> None:
    mothtrap.set_extra("cart", 1)
    mothtrap.set_extra("order_id", 1)
    log.error("payment failed", extra={"order_id": 991, "api_token": "abc", "_private": 1})
    event = only_event(memory)
    # The value that the app set stays.
    assert event["extra"] == {
        "cart": 1,
        "order_id": 1,
        "log_order_id": 991,
        "api_token": FILTERED,
    }
    assert "exceptions" not in event


def test_the_text_of_a_log_record_with_an_exception(
    memory: mothtrap.MemoryTransport, log: logging.Logger
) -> None:
    log.error("order %s failed", 7, exc_info=raised(ValueError("x")), extra={"step": "pay"})
    event = only_event(memory)
    assert event["extra"] == {"step": "pay", "log_message": "order 7 failed"}
    assert event["message"]["formatted"] == "order 7 failed"
    assert event["exceptions"][0]["message"] == "x"


def test_a_record_with_no_extra_adds_nothing(
    memory: mothtrap.MemoryTransport, log: logging.Logger
) -> None:
    formatter = logging.Formatter("%(asctime)s %(message)s", datefmt="%H")
    handler = logging.StreamHandler(open("/dev/null", "w"))  # noqa: SIM115
    handler.setFormatter(formatter)
    log.addHandler(handler)
    try:
        log.error("a", stack_info=True)
        # The app gives the arguments of the message two times, as Celery does.
        data = {"name": "x"}
        log.error("b %(name)s", data, extra={"data": data})
    finally:
        log.removeHandler(handler)
        handler.stream.close()
    assert ["extra" in event for event in events(memory)] == [False, False]


def test_a_large_extra_costs_little(memory: mothtrap.MemoryTransport, log: logging.Logger) -> None:
    class Bad:
        def __repr__(self) -> str:
            raise RuntimeError

    loop: list[Any] = []
    loop.append(loop)
    extra = {"bad": Bad(), "loop": loop, "long": "x" * 10_000_000}
    log.error("x", extra={**extra, **{f"k{n}": n for n in range(100_000)}})
    found = only_event(memory)["extra"]
    assert len(found) <= 101
    assert found["bad"].endswith("Bad]")
    assert len(found["long"]) == 1024


def test_the_request_of_a_django_record_stays_out(
    memory: mothtrap.MemoryTransport, log: logging.Logger
) -> None:
    logging.getLogger("django.request").error("x", extra={"request": "GET /?t=1", "status_code": 1})
    log.error("x", extra={"request": "r-1"})
    first, second = events(memory)
    assert first["extra"] == {"status_code": 1}
    assert second["extra"] == {"request": "r-1"}


def test_the_hint_has_the_log_record(memory: mothtrap.MemoryTransport) -> None:
    hints: list[Any] = []

    def before_send(event: Any, hint: Any) -> Any:
        hints.append(hint)
        return event

    start(memory, logging_event_level=logging.ERROR, before_send=before_send)
    error = raised(ValueError("x"))
    logging.getLogger("tests.data").error("a", extra={"n": 1})
    logging.getLogger("tests.data").error("b", exc_info=error)
    mothtrap.capture_exception(raised(KeyError()))
    assert [type(hint.get("log_record")) for hint in hints] == [
        logging.LogRecord,
        logging.LogRecord,
        type(None),
    ]
    assert hints[0]["log_record"].n == 1
    assert hints[1]["exception"] is error


# The user


def test_the_custom_fields_of_the_user(memory: mothtrap.MemoryTransport) -> None:
    start(memory)
    mothtrap.set_user(
        {
            "id": 7,
            "plan": "pro",
            "session_token": "abc",
            "contact": "ana@example.com",
            "data": {"team": 3, "plan": "from data"},
        }
    )
    mothtrap.capture_message("x")
    assert only_event(memory)["user"] == {
        "id": "7",
        "data": {
            "plan": "from data",
            "session_token": FILTERED,
            "contact": "ana@example.com",
            "team": 3,
        },
    }


KNOWN = {
    "id": "7",
    "email": "ana@example.com",
    "username": "ana",
    "name": "Ana",
    "ip_address": "10.0.0.1",
}
OWN = {
    "first_name": "Ana",
    "lastName": "Gil",
    "work_email": "ana@work.example.com",
    "note": "Write to ana@example.com",
    "last_login_ip": "10.0.0.2",
    "phone": "+52 1 55 1234 5678",
    "mobilePhone": "5215512345678",
    "tel\u00e9fono": "5215512345678",
    "address": {"city": "Puebla", "street": "Reforma 1"},
    "birthday": "2000-01-01",
    "email_verified": True,
    "team": {"name": "Blue", "owner": {"name": "Eva", "email": "eva@example.com"}},
    "emails": ["a@example.com", "b@example.com"],
}
USER_OPTIONS = ("send_user_name", "send_user_email", "send_user_ip")


@pytest.mark.parametrize("scrub", [True, False])
@pytest.mark.parametrize("allowed", [True, False])
def test_the_user_of_the_app_goes_out_complete(
    memory: mothtrap.MemoryTransport, scrub: bool, allowed: bool
) -> None:
    lines: list[str] = []
    options: dict[str, Any] = dict.fromkeys(USER_OPTIONS, allowed)
    start(memory, scrub=scrub, debug=True, logger=lines.append, **options)
    lines.clear()
    for user in ({**KNOWN, **OWN}, {**KNOWN, "data": OWN}):
        memory.clear()
        mothtrap.set_user(user)
        mothtrap.capture_message("x")
        assert only_event(memory)["user"] == {**KNOWN, "data": OWN}
    assert not [line for line in lines if "user" in line]


CREDENTIALS = {
    "password": "hunter2",
    "api_token": "hunter2",
    "sessionCookie": "hunter2",
    "client_secret": "hunter2",
    "card_number": "4111 1111 1111 1111",
}


def test_the_credentials_of_the_user_never_go_out(memory: mothtrap.MemoryTransport) -> None:
    start(memory)
    filtered = dict.fromkeys(CREDENTIALS, FILTERED)
    mothtrap.set_user(
        {
            **KNOWN,
            **CREDENTIALS,
            "profile": {"email": "ana@example.com", "deep": CREDENTIALS},
            "note": "card 4111 1111 1111 1111 password=hunter2 of ana@example.com",
            "site": "https://ana:hunter2@example.com/x",
        }
    )
    mothtrap.capture_message("x")
    user = only_event(memory)["user"]
    assert user == {
        **KNOWN,
        "data": {
            **filtered,
            "profile": {"email": "ana@example.com", "deep": filtered},
            "note": f"card {FILTERED} password={FILTERED} of ana@example.com",
            "site": f"https://ana:{FILTERED}@example.com/x",
        },
    }


def test_a_credential_in_a_field_of_the_protocol(sdk: mothtrap.MemoryTransport) -> None:
    mothtrap.set_user({"id": "4111111111111111", "name": "password=hunter2"})
    mothtrap.capture_message("x")
    # An id can have the digits of a card number.
    assert only_event(sdk)["user"] == {"id": "4111111111111111", "name": f"password={FILTERED}"}


def test_the_credentials_next_to_data_with_no_scrub(memory: mothtrap.MemoryTransport) -> None:
    start(memory, scrub=False)
    mothtrap.set_user({"id": 7, "password": "hunter2", "data": {"password": "as it is"}})
    mothtrap.capture_message("x")
    assert only_event(memory)["user"]["data"] == {"password": "as it is"}
    memory.clear()
    mothtrap.set_user({"id": 7, "password": "hunter2"})
    mothtrap.capture_message("x")
    assert only_event(memory)["user"]["data"] == {"password": FILTERED}


def test_the_allow_list_applies_to_the_user(memory: mothtrap.MemoryTransport) -> None:
    start(memory, scrub_allow=["token_plan"], scrub_fields=["badge"])
    mothtrap.set_user({"id": 7, "token_plan": "pro", "badge": "x"})
    mothtrap.capture_message("x")
    assert only_event(memory)["user"]["data"] == {"token_plan": "pro", "badge": FILTERED}


def test_a_field_of_the_protocol_with_another_type(sdk: mothtrap.MemoryTransport) -> None:
    mothtrap.set_user(
        {
            "id": 7,
            "name": {"first": "Ana"},
            "username": 42,
            "email": None,
            "ip_address": ipaddress.ip_address("10.0.0.1"),
        }
    )
    mothtrap.capture_message("x")
    assert only_event(sdk)["user"] == {
        "id": "7",
        "username": "42",
        "ip_address": "10.0.0.1",
        "data": {"name": {"first": "Ana"}},
    }


def test_the_user_with_no_id(sdk: mothtrap.MemoryTransport) -> None:
    mothtrap.set_user({"email": "ana@example.com"})
    mothtrap.capture_message("x")
    assert only_event(sdk)["user"] == {"email": "ana@example.com"}


class Record:
    """A record of a database, for example a model of Django or of SQLAlchemy."""

    def __init__(self, **fields: Any) -> None:
        vars(self).update(fields)


@pytest.mark.parametrize("record", [Record(id=7, email="a@b.co"), Record(pk=7, password="x")])
def test_a_record_gives_only_its_id(memory: mothtrap.MemoryTransport, record: Any) -> None:
    lines: list[str] = []
    start(memory, debug=True, logger=lines.append)
    mothtrap.set_user(record)
    mothtrap.capture_message("x")
    assert only_event(memory)["user"] == {"id": "7"}
    assert sum("takes only its id" in line for line in lines) == 1


def test_a_record_that_fails_never_keeps_the_user_before(sdk: mothtrap.MemoryTransport) -> None:
    class Broken:
        @property
        def id(self) -> int:
            raise RuntimeError

    mothtrap.set_user({"id": "before"})
    mothtrap.set_user(Broken())  # type: ignore[arg-type]
    mothtrap.capture_message("x")
    assert "user" not in only_event(sdk)


def test_before_send_sees_and_changes_the_final_user(memory: mothtrap.MemoryTransport) -> None:
    seen: list[Any] = []

    def before_send(event: dict[str, Any], _hint: Any) -> dict[str, Any]:
        seen.append(copy.deepcopy(event["user"]))
        del event["user"]["email"]
        return event

    start(memory, before_send=before_send)
    mothtrap.set_user({**KNOWN, "plan": "pro", "password": "hunter2"})
    mothtrap.capture_message("x")
    data = {"plan": "pro", "password": FILTERED}
    assert seen == [{**KNOWN, "data": data}]
    assert "email" not in only_event(memory)["user"]


# The user that the SDK finds


def found_user(user: dict[str, Any] | None, ip: str | None = "10.0.0.9") -> None:
    info = RequestInfo(request={"method": "GET"}, user=user, ip=ip)
    mothtrap.get_current_scope().set_request_factory(lambda: info)


FOUND = {"id": 7, "email": "ana@example.com", "username": "ana", "name": "Ana", "phone": "1"}


def test_the_sdk_sends_only_the_id_of_the_user_that_it_finds(
    sdk: mothtrap.MemoryTransport,
) -> None:
    found_user(FOUND)
    mothtrap.capture_message("x")
    assert only_event(sdk)["user"] == {"id": "7", "ip_address": "10.0.0.9"}


@pytest.mark.parametrize(
    ("option", "added"),
    [
        ("send_user_email", {"email": "ana@example.com"}),
        ("send_user_name", {"username": "ana", "name": "Ana"}),
    ],
)
def test_each_option_adds_its_fields_to_the_found_user(
    memory: mothtrap.MemoryTransport, option: str, added: dict[str, str]
) -> None:
    start(memory, send_user_ip=False, **{option: True})
    found_user(FOUND)
    mothtrap.capture_message("x")
    assert only_event(memory)["user"] == {"id": "7", **added}


def test_the_user_of_the_app_wins(memory: mothtrap.MemoryTransport) -> None:
    start(memory, **dict.fromkeys(USER_OPTIONS, True))
    found_user(FOUND)
    mothtrap.set_user({"id": "mine", "ip_address": "10.0.0.1"})
    mothtrap.capture_message("x")
    mothtrap.set_user({"id": "mine"})
    mothtrap.capture_message("x")
    first, second = events(memory)
    assert first["user"] == {"id": "mine", "ip_address": "10.0.0.1"}
    # The app gave no address, so the option adds the address of the request.
    assert second["user"] == {"id": "mine", "ip_address": "10.0.0.9"}


def test_none_removes_the_user(sdk: mothtrap.MemoryTransport) -> None:
    mothtrap.get_global_scope().set_user({"id": "global"})
    found_user(FOUND)
    mothtrap.set_user({"id": "mine"})
    mothtrap.set_user(None)
    mothtrap.capture_message("x")
    assert only_event(sdk)["user"] == {"ip_address": "10.0.0.9"}


def test_none_in_the_global_scope_keeps_the_user_of_a_request(
    sdk: mothtrap.MemoryTransport,
) -> None:
    mothtrap.get_global_scope().set_user(None)
    found_user(FOUND)
    mothtrap.capture_message("x")
    assert only_event(sdk)["user"] == {"id": "7", "ip_address": "10.0.0.9"}


def test_a_hostile_user_does_no_harm(sdk: mothtrap.MemoryTransport) -> None:
    class Key:
        def __str__(self) -> str:
            raise RuntimeError

    loop: dict[Any, Any] = {Key(): 1, 7: "seven"}
    loop["self"] = loop
    mothtrap.set_user({"id": 1, **{f"k{n}": n for n in range(100_000)}, **loop})
    mothtrap.capture_message("x")
    user = only_event(sdk)["user"]
    assert user["id"] == "1"
    assert len(user["data"]) <= 101


# The size


LARGE = {f"k{n}": "x" * 1000 for n in range(2000)}
SMALL = {f"old{n}": "y" * 900 for n in range(90)}


@pytest.mark.parametrize("part", ["exception", "extra", "message", "notes", "user", "all"])
def test_2_mb_of_new_data_never_cost_the_data_of_the_app(
    memory: mothtrap.MemoryTransport, part: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    # This test is about the size of an event, not about the limit of the scrubber.
    monkeypatch.setattr(Budget, "EVENT", 100_000_000)
    monkeypatch.setattr(Budget, "SECONDS", 60.0)
    start(memory, logging_event_level=logging.ERROR, send_exception_properties=True)
    parts = {part, *(("exception", "extra", "message", "notes", "user") if part == "all" else ())}
    for key, value in SMALL.items():
        mothtrap.set_extra(key, value)
    mothtrap.set_context("shop", {"cart": "z" * 1000})
    # The contexts of the app are near the limit of 1 MiB.
    for number in range(8):
        big = {f"c{n}": "z" * 1000 for n in range(90)}
        mothtrap.set_context(f"app{number}", big)
    mothtrap.set_user({"id": 7, "data": {"plan": "pro"}, **(LARGE if "user" in parts else {})})
    nested: dict[str, Any] = {f"group{n}": [LARGE] * 100 for n in range(100)}
    fields = nested if "exception" in parts else {}
    error = ApiError(**fields)
    if "notes" in parts:
        error.__notes__ = ["n" * 20_000] * 100  # type: ignore[attr-defined]
    logging.getLogger("tests.data").error(
        "m" * 2_000_000 if "message" in parts else "m",
        exc_info=raised(error),
        extra=nested if "extra" in parts else {},
    )
    event = only_event(memory)
    assert {key: event["extra"][key] for key in SMALL} == SMALL
    assert event["contexts"]["shop"] == {"cart": "z" * 1000}
    assert len(event["contexts"]["app7"]) == 90
    assert event["user"]["id"] == "7"
    assert event["user"]["data"]["plan"] == "pro"
    assert event["exceptions"][0]["frames"]


def test_slow_new_data_does_not_use_the_time_of_the_data_of_the_app(
    memory: mothtrap.MemoryTransport, log: logging.Logger
) -> None:
    class Slow:
        def __repr__(self) -> str:
            time.sleep(0.06)
            return "slow"

    class Fast:
        def __repr__(self) -> str:
            return "fast"

    mothtrap.set_extra("mine", Fast())
    mothtrap.set_context("mine", {"value": Fast()})
    log.error("x", extra={f"slow{n}": Slow() for n in range(50)})
    event = only_event(memory)
    assert event["extra"]["mine"] == "fast"
    assert event["contexts"]["mine"] == {"value": "fast"}


def test_the_tags_option_never_cost_a_tag_of_the_app(memory: mothtrap.MemoryTransport) -> None:
    start(memory, tags={f"t{n}": n for n in range(300)})
    mothtrap.set_tag("mine", "yes")
    mothtrap.capture_message("x")
    assert only_event(memory)["tags"]["mine"] == "yes"


# The table of keys for all the languages

TABLE = json.loads((Path(__file__).parent / "keys.json").read_text(encoding="utf-8"))


def test_the_table_of_user_fields(sdk: mothtrap.MemoryTransport) -> None:
    groups = [name for name in TABLE if name.startswith("user_")]
    assert len(groups) == 5
    keys = [key for name in groups for key in TABLE[name]]
    for key in keys:
        mothtrap.set_user({key: "text"})
        mothtrap.capture_message("x")
    for key, event in zip(keys, events(sdk), strict=True):
        user = event["user"]
        assert (user.get(key) or user["data"][key]) == "text", key


def test_the_requests_of_an_exception_never_go_out(memory: mothtrap.MemoryTransport) -> None:
    mothtrap.init(transport=memory, register_error_handlers=False, send_exception_properties=True)
    error = ValueError("x")
    blocked = "config request response headers body requestHeaders responseBody requestBodyValues"
    libraries = "doc content resp req history args kwargs task_args resp_content raw_content"
    for name in (*blocked.split(), *libraries.split(), "response_data", "http_response"):
        vars(error)[name] = "private"
    vars(error).update(request_id="r-1", response_status={"private": 1}, retries=2)
    mothtrap.capture_exception(error)
    assert only_event(memory)["contexts"]["exception"] == {"request_id": "r-1", "retries": 2}


# A cut comes after the value rules


@pytest.mark.parametrize("size", [1000, 1010, 1023, 1024, 2030, 2047, 2048, 5000])
@pytest.mark.parametrize(
    "secret",
    [
        "postgres://app:hunter2hunter2@db.example.com/x",
        "hunter2.hunter2@example.com",
        'password="hunter2 hunter2"',
        "eyJhbGciOi.eyJodW50ZXIyIOi.hunter2hunter2",
        "sk-hunter2" + "a1" * 30,
        "password=hunter2" + "x" * 3000,
        '{"password": "hunter2' + "x y" * 1000 + '"}',
        "eyJhbGciOihunter2" + "x" * 2000 + ".eyJodW50.abc",
    ],
)
def test_a_cut_never_shows_a_part_of_a_secret(
    sdk: mothtrap.MemoryTransport, size: int, secret: str
) -> None:
    for space in range(0, 60, 4):
        text = "a " * ((size - space) // 2) + " " + secret + " end " * 1000
        mothtrap.set_extra("text", text)
        mothtrap.capture_message("x")
    for event in events(sdk):
        out = event["extra"]["text"]
        assert "hunter" not in out
        assert len(out) <= 1024
        assert out.startswith("a a a")
        assert out.endswith("...")


def test_a_cut_text_with_no_secret_stays_the_same(memory: mothtrap.MemoryTransport) -> None:
    text = "word " * 5000
    out = {}
    for scrub in (True, False):
        memory.clear()
        mothtrap.init(transport=memory, register_error_handlers=False, scrub=scrub)
        mothtrap.set_extra("text", text)
        mothtrap.add_breadcrumb(text)
        mothtrap.capture_exception(ValueError(text))
        event = only_event(memory)
        out[scrub] = [
            event["extra"]["text"],
            event["breadcrumbs"][0]["message"],
            event["exceptions"][0]["message"],
        ]
    assert out[True] == out[False] == [text[: size - 3] + "..." for size in (1024, 8192, 8192)]


# Rules that no other test needed


def test_the_start_of_a_secret_at_the_end_of_a_cut_text(sdk: mothtrap.MemoryTransport) -> None:
    # The scrubber reads 9,216 characters. The filtered password makes the text shorter, so
    # the end of these characters is in the event. It has only a part of the email address.
    text = "password=" + "a" * 1500 + " "
    text += "b" * (9216 - len(text) - 9) + " jane.doe@example.com"
    mothtrap.capture_message(text)
    out = only_event(sdk)["message"]["formatted"]
    assert out.startswith(f"password={FILTERED} b")
    assert "jane" not in out


def test_the_new_data_has_a_limit_of_names_and_of_values(
    memory: mothtrap.MemoryTransport, log: logging.Logger
) -> None:
    start(memory, logging_event_level=logging.ERROR)
    for number in range(95):
        mothtrap.set_extra(f"own{number}", number)
    more = {f"more{number}": [list(range(90))] * 90 for number in range(20)}
    log.error("x", extra=more)
    extra = only_event(memory)["extra"]
    assert len(extra) == 100
    assert all(extra[f"own{number}"] == number for number in range(95))
    assert len(json.dumps(extra)) < 6_000

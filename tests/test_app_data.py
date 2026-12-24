"""Tests that the SDK keeps the data that the app gives: the fields and the notes of an
exception, the data of a log call, and the custom fields of the user."""

from __future__ import annotations

import http
import json
import logging
import sys
import time
from pathlib import Path
from typing import Any

import pytest

import mothtrap
from mothtrap._app_data import _option_of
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
        "id": 7,
        "data": {
            "plan": "from data",
            "session_token": FILTERED,
            "contact": FILTERED,
            "team": 3,
        },
    }


PRIVATE = {
    "email": "ana@example.com",
    "username": "ana",
    "name": "Ana",
    "first_name": "Ana",
    "lastName": "Gil",
    "full-name": "Ana Gil",
    "nickname": "ana",
    "ip_address": "10.0.0.1",
    "ip": "10.0.0.1",
    "last_login_ip": "10.0.0.1",
    "loginIPv4": "10.0.0.1",
    "remote_addr": "10.0.0.1",
}


def test_the_private_fields_of_the_user_obey_their_options(
    memory: mothtrap.MemoryTransport,
) -> None:
    lines: list[str] = []
    start(memory, debug=True, logger=lines.append)
    mothtrap.set_user({"id": 7, **PRIVATE, "profile": {"first_name": "Ana", "level": 2}})
    lines.clear()
    mothtrap.capture_message("x")
    assert only_event(memory)["user"] == {"id": 7, "data": {"profile": {"level": 2}}}
    assert len(lines) == 3
    for option in ("send_user_email", "send_user_name", "send_user_ip"):
        assert sum(option in line for line in lines) == 1
    assert "ana" not in "".join(lines).lower()


def test_the_private_fields_with_their_options(memory: mothtrap.MemoryTransport) -> None:
    start(memory, send_user_email=True, send_user_name=True, send_user_ip=True)
    mothtrap.set_user({"id": 7, **PRIVATE})
    mothtrap.capture_message("x")
    top = ("email", "username", "name", "ip_address")
    assert only_event(memory)["user"] == {
        "id": 7,
        **{name: PRIVATE[name] for name in top},
        "data": {name: value for name, value in PRIVATE.items() if name not in top},
    }


CONTACT = {
    "phone": "5512345678",
    "mobilePhone": "5512345678",
    "address": {"city": "Puebla"},
    "home_address": "x",
    "street": "x",
    "birthday": "2000-01-01",
    "birth_date": "2000-01-01",
    "dob": "2000-01-01",
}


def test_the_contact_data_of_the_user_is_filtered(memory: mothtrap.MemoryTransport) -> None:
    start(memory)
    mothtrap.set_user({"id": 7, **CONTACT, "city": "Puebla", "tel": "1", "hotel": "Sol"})
    mothtrap.capture_message("x")
    assert only_event(memory)["user"]["data"] == {
        **dict.fromkeys(CONTACT, FILTERED),
        "city": "Puebla",
        "tel": FILTERED,
        "hotel": "Sol",
    }
    memory.clear()
    start(memory, scrub_allow=["birthday", "home-address"])
    mothtrap.set_user({"birthday": "2000-01-01", "home_address": "x", "phone": "1"})
    mothtrap.capture_message("x")
    assert only_event(memory)["user"]["data"] == {
        "birthday": "2000-01-01",
        "home_address": "x",
        "phone": FILTERED,
    }


@pytest.mark.parametrize("scrub", [True, False])
def test_the_names_of_the_protocol_in_user_data_obey_their_options(
    memory: mothtrap.MemoryTransport, scrub: bool
) -> None:
    lines: list[str] = []
    private = {
        "Email": "ana@example.com",
        "name": "Ana",
        "user_name": "ana",
        "ip": "10.0.0.1",
        "IP-Address": "10.0.0.1",
    }
    # Your code chose the other names, so they go out as in the version before.
    data = {"phone": "5512345678", "plan": "pro", "first_name": "Ana", "boss": {"name": "Eva"}}
    start(memory, scrub=scrub, debug=True, logger=lines.append)
    mothtrap.set_user({"id": 7, "data": {**private, **data}})
    lines.clear()
    mothtrap.capture_message("x")
    assert only_event(memory)["user"] == {"id": 7, "data": data}
    assert len(lines) == 3
    memory.clear()
    start(memory, scrub=scrub, send_user_email=True, send_user_name=True, send_user_ip=True)
    mothtrap.set_user({"id": 7, "data": {**private, **data}})
    mothtrap.capture_message("x")
    assert only_event(memory)["user"] == {"id": 7, "data": {**private, **data}}


def test_the_user_data_with_only_private_names(sdk: mothtrap.MemoryTransport) -> None:
    mothtrap.set_user({"data": {"email": "ana@example.com"}})
    mothtrap.capture_message("x")
    assert "user" not in only_event(sdk)


def test_a_hostile_user_does_no_harm(sdk: mothtrap.MemoryTransport) -> None:
    class Key:
        def __str__(self) -> str:
            raise RuntimeError

    loop: dict[Any, Any] = {Key(): 1, 7: "seven"}
    loop["self"] = loop
    mothtrap.set_user({"id": 1, **{f"k{n}": n for n in range(100_000)}, **loop})
    mothtrap.capture_message("x")
    user = only_event(sdk)["user"]
    assert user["id"] == 1
    assert len(user["data"]) <= 101


# The size


LARGE = {f"k{n}": "x" * 1000 for n in range(2000)}
SMALL = {f"old{n}": "y" * 900 for n in range(90)}


@pytest.mark.parametrize("part", ["exception", "extra", "message", "notes", "user", "all"])
def test_2_mb_of_new_data_never_cost_the_data_of_the_app(
    memory: mothtrap.MemoryTransport, part: str
) -> None:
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
    assert event["user"]["id"] == 7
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
USER_OPTIONS = ("send_user_name", "send_user_email", "send_user_ip")


@pytest.mark.parametrize("scrub", [True, False])
@pytest.mark.parametrize("option", USER_OPTIONS)
def test_the_table_of_user_fields(
    memory: mothtrap.MemoryTransport, option: str, scrub: bool
) -> None:
    group = option.replace("send_", "") + "_option"

    def sent(**options: Any) -> dict[str, Any]:
        memory.clear()
        mothtrap.init(transport=memory, register_error_handlers=False, scrub=scrub, **options)
        found = {}
        for key in TABLE[group]:
            mothtrap.set_user({key: "text"})
            mothtrap.capture_message("x")
        for key, event in zip(TABLE[group], events(memory), strict=True):
            user = event.get("user", {})
            found[key] = user.get(key) or user.get("data", {}).get(key)
        return found

    assert set(sent().values()) == {None}
    others = {name: True for name in USER_OPTIONS if name != option}
    assert set(sent(**others).values()) == {None}
    assert set(sent(**{option: True}).values()) == {"text"}


@pytest.mark.parametrize("scrub", [True, False])
def test_the_table_of_contact_fields(memory: mothtrap.MemoryTransport, scrub: bool) -> None:
    keys = [*TABLE["user_contact_filtered"], *TABLE["user_stays"]]
    mothtrap.init(transport=memory, register_error_handlers=False, scrub=scrub)
    mothtrap.set_user({**dict.fromkeys(keys, "text"), "password": "hunter2"})
    mothtrap.capture_message("x")
    assert only_event(memory)["user"]["data"] == {
        **dict.fromkeys(TABLE["user_contact_filtered"], FILTERED),
        **dict.fromkeys(TABLE["user_stays"], "text"),
        "password": FILTERED,
    }


GLUED = {
    "send_user_name": "middlename givenname familyname nickname displayname namelast name_2",
    "send_user_email": "useremail emailaddress workemail correoelectronico",
    "send_user_ip": "ipaddress clientip userip remoteaddr loginip lastloginip",
    "scrub_allow": "cellphone homephone phonenumbers birthdate streetaddress postaladdress"
    " numerocelular telefonofijo fechadenacimiento mobilenumber2",
}


def test_the_words_of_a_person_with_no_separator(memory: mothtrap.MemoryTransport) -> None:
    for option, names in GLUED.items():
        for name in names.split():
            for key in (name, name.upper(), name.capitalize()):
                assert _option_of(key, "") == option, key
    assert [
        key
        for key in (
            "filename",
            "hostname",
            "tablename",
            "addressee",
            "hotel",
            "zip",
            "shipping",
            "tip",
        )
        if _option_of(key, "")
    ] == []


def test_a_nested_name_is_the_name_of_a_person(sdk: mothtrap.MemoryTransport) -> None:
    stay = {
        "current_team": {"name": "Blue", "id": 1},
        "teams": [{"name": "Blue"}, {"name": "Red"}],
        "company": {"name": "Acme"},
        "companies": [{"name": "Acme"}],
        "organisation": {"name": "Acme", "plan": {"name": "Pro"}},
    }
    names = {
        "profile": {"name": "Ana", "age": 3},
        "emergency_contact": {"name": "Ana"},
        "team_owner": {"name": "Ana"},
        "teams_x": [{"nombre": "Ana"}],
        "company": {**stay["company"], "owner": {"name": "Ana"}},  # type: ignore[dict-item]
    }
    mothtrap.set_user({**stay, **names})
    mothtrap.capture_message("x")
    data = only_event(sdk)["user"]["data"]
    assert "Ana" not in json.dumps(data)
    assert data["profile"] == {"age": 3}
    assert data["company"] == {"name": "Acme", "owner": {}}
    assert {key: data[key] for key in stay if key != "company"} == {
        key: value for key, value in stay.items() if key != "company"
    }


def test_usual_user_fields_stay(sdk: mothtrap.MemoryTransport) -> None:
    fields = {
        "email_verified": True,
        "email_verified_at": "2026-01-01",
        "phone_verified": "yes",
        "address_id": 7,
        "last_login": "2026-01-01",
        "company_name": "Acme",
        "team": {"name": "Blue"},
        "zip": "01000",
        "hotel": "Sol",
    }
    mothtrap.set_user(fields)
    mothtrap.capture_message("x")
    assert only_event(sdk)["user"]["data"] == fields


def test_an_email_address_that_the_app_allows(memory: mothtrap.MemoryTransport) -> None:
    mothtrap.init(
        transport=memory,
        register_error_handlers=False,
        send_user_email=True,
        scrub_fields=["boss"],
    )
    mothtrap.set_user(
        {
            "work_email": "a@example.com",
            "email2": "x a@example.com",
            "b": "b@c.com",
            "boss_email": "c@example.com",
        }
    )
    mothtrap.capture_message("x")
    assert only_event(memory)["user"]["data"] == {
        "boss_email": FILTERED,
        "work_email": "a@example.com",
        "email2": f"x {FILTERED}",
        "b": FILTERED,
    }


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


def test_an_email_address_in_user_data_needs_the_option(memory: mothtrap.MemoryTransport) -> None:
    for allowed, text in ((False, FILTERED), (True, "a@example.com")):
        memory.clear()
        start(memory, send_user_email=allowed)
        mothtrap.set_user({"id": 7, "data": {"work_email": "a@example.com"}})
        mothtrap.capture_message("x")
        assert only_event(memory)["user"]["data"] == {"work_email": text}


def test_the_accents_of_a_key_do_not_hide_it(sdk: mothtrap.MemoryTransport) -> None:
    keys = ["teléfono", "Dirección", "móvil", "cumpleaños", "tele\u0301fono"]
    mothtrap.set_user(dict.fromkeys(keys, "private"))
    mothtrap.capture_message("x")
    assert only_event(sdk)["user"]["data"] == dict.fromkeys(keys, FILTERED)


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

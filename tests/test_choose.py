"""Tests of the options that choose what the app reports: the ignore rules, the lowest
level, the tags, and the environment variables."""

from __future__ import annotations

import logging
import re
import sys
from collections.abc import Callable, Iterator
from types import SimpleNamespace
from typing import Any

import pytest

import mothtrap
from mothtrap.scope import get_global_scope
from mothtrap.transport import SendState

from .conftest import SERVER_KEY, events, only_event


class Broken(Exception):
    def __str__(self) -> str:
        raise RuntimeError("no text")


def boom(text: str = "boom") -> Exception:
    try:
        raise ValueError(text)
    except ValueError as error:
        return error


@pytest.fixture
def lines() -> list[str]:
    return []


@pytest.fixture
def start(memory: mothtrap.MemoryTransport, lines: list[str]) -> Callable[..., Any]:
    def init(**options: Any) -> mothtrap.Client:
        return mothtrap.init(
            **{
                "transport": memory,
                "register_error_handlers": False,
                "logging_breadcrumb_level": None,
                "logger": lines.append,
                **options,
            }
        )

    return init


@pytest.fixture
def log() -> Iterator[Callable[[str], logging.Logger]]:
    found: list[logging.Logger] = []

    def get(name: str) -> logging.Logger:
        logger = logging.getLogger(name)
        logger.setLevel(logging.DEBUG)
        found.append(logger)
        return logger

    yield get
    for logger in found:
        logger.setLevel(logging.NOTSET)


# ignore_messages


def test_a_text_ignores_each_message_that_contains_it(
    start: Any, memory: mothtrap.MemoryTransport
) -> None:
    start(ignore_messages=["reset by peer", re.compile(r"^timeout \d+", re.I)])
    assert mothtrap.capture_exception(boom("Connection reset by peer")) is None
    assert mothtrap.capture_exception(boom("Timeout 30 of the pool")) is None
    assert mothtrap.capture_message("The connection was reset by peer") is None
    assert mothtrap.capture_event({"message": {"formatted": "x reset by peer x"}}) is None
    assert mothtrap.capture_event({"exceptions": [{"message": "timeout 1"}]}) is None
    assert mothtrap.capture_exception(boom("A timeout 30")) is not None
    assert only_event(memory)["exceptions"][0]["message"] == "A timeout 30"


def test_the_template_and_the_text_of_a_message_count(
    start: Any, memory: mothtrap.MemoryTransport
) -> None:
    start(ignore_messages=["Order {order}", "of ana"])
    assert mothtrap.capture_message("Order {order} failed", params={"order": 7}) is None
    assert mothtrap.capture_message("Cart {cart} is empty", params={"cart": "of ana"}) is None
    assert events(memory) == []


def test_the_text_of_a_log_line_with_an_exception_counts(
    start: Any, memory: mothtrap.MemoryTransport, log: Any
) -> None:
    start(ignore_messages=["Payment 7"], logging_event_level=logging.ERROR)
    error = boom()
    log("tests.shop").error("Payment %s failed", 7, exc_info=error)
    assert events(memory) == []
    # The rule ignored the log line, not the exception.
    mothtrap.capture_exception(error)
    assert len(events(memory)) == 1


def test_an_exception_with_no_text_does_not_stop_the_rules(
    start: Any, memory: mothtrap.MemoryTransport
) -> None:
    start(ignore_messages=["boom"])
    assert mothtrap.capture_exception(Broken()) is not None


def test_a_very_long_message_costs_little(start: Any, memory: mothtrap.MemoryTransport) -> None:
    start(ignore_messages=[re.compile("z$"), "end"])
    # Only the text that the event keeps counts.
    assert mothtrap.capture_exception(boom("a" * 10_000_000 + "end")) is not None


# ignore_transactions


def test_a_transaction_is_equal_or_has_a_wildcard(
    start: Any, memory: mothtrap.MemoryTransport
) -> None:
    start(ignore_transactions=["GET /health", "POST /hooks/*", re.compile("internal"), "a[b].c"])
    for name in ("GET /health", "POST /hooks/stripe/{id}", "GET /internal/x", "a[b].c"):
        with mothtrap.new_scope() as scope:
            scope.set_transaction(name)
            assert mothtrap.capture_message("x") is None, name
    assert mothtrap.capture_event({"message": {}, "transaction": "GET /health"}) is None
    for name in ("GET /health/deep", "PUT /hooks/x", "ab.c"):
        with mothtrap.new_scope() as scope:
            scope.set_transaction(name)
            assert mothtrap.capture_message("x") is not None, name
    assert mothtrap.capture_message("no transaction") is not None


def test_the_transaction_of_a_handled_capture_in_an_endpoint(
    start: Any, memory: mothtrap.MemoryTransport
) -> None:
    pytest.importorskip("fastapi")
    from fastapi import FastAPI
    from fastapi.testclient import TestClient

    from mothtrap.integrations.asgi import MothtrapASGIMiddleware

    start(ignore_transactions=["GET /health"])
    app = FastAPI()

    async def view(item: str = "") -> None:
        mothtrap.capture_exception(boom())

    app.get("/health")(view)
    app.get("/items/{item}")(view)
    app.add_middleware(MothtrapASGIMiddleware)
    client = TestClient(app)
    client.get("/health")
    client.get("/items/7")
    assert only_event(memory)["transaction"] == "GET /items/{item}"


def test_a_transaction_of_the_app_wins(start: Any, memory: mothtrap.MemoryTransport) -> None:
    start()
    with mothtrap.isolation_scope() as scope:
        scope.set_transaction_factory(lambda: "GET /route")
        mothtrap.capture_message("a")
        scope.set_transaction("mine")
        mothtrap.capture_message("b")
        with mothtrap.isolation_scope() as inner:
            inner.set_transaction(None)
            mothtrap.capture_message("c")
    assert [event.get("transaction") for event in events(memory)] == ["GET /route", "mine", None]


# ignore_loggers


def test_a_logger_is_ignored_with_its_children(
    start: Any, memory: mothtrap.MemoryTransport, log: Any
) -> None:
    start(
        ignore_loggers=["noisy", "pool.*.retry", re.compile("^x+$")],
        logging_event_level=logging.ERROR,
        logging_breadcrumb_level=logging.INFO,
    )
    for name in ("noisy", "noisy.child.deep", "pool.a.retry", "pool.a.retry.b", "xxx"):
        log(name).error("from %s", name)
    for name in ("noisyness", "pool", "pool.a", "xxy"):
        log(name).error("from %s", name)
    found = events(memory)
    assert [event["logger"] for event in found] == ["noisyness", "pool", "pool.a", "xxy"]
    # An ignored logger also gives no breadcrumb.
    log("noisy").info("a crumb")
    log("tests.shop").info("a good crumb")
    mothtrap.capture_message("x")
    crumbs = events(memory)[-1]["breadcrumbs"]
    assert [crumb["message"] for crumb in crumbs] == ["a good crumb"]


def test_the_exception_of_an_ignored_logger_can_go_out_later(
    start: Any, memory: mothtrap.MemoryTransport, log: Any
) -> None:
    start(ignore_loggers=["noisy"], logging_event_level=logging.ERROR)
    error = boom()
    log("noisy").error("x", exc_info=error)
    assert mothtrap.capture_exception(error) is not None
    assert len(events(memory)) == 1


def test_an_ignored_logger_formats_no_record(
    start: Any, memory: mothtrap.MemoryTransport, log: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    calls: list[object] = []
    for module in ("client", "integrations.logging"):
        monkeypatch.setattr(f"mothtrap.{module}.record_text", lambda record: calls.append(record))
    start(ignore_loggers=["noisy"], ignore_messages=["x"], logging_event_level=logging.ERROR)
    log("noisy").error("x")
    log("noisy").info("x")
    assert calls == []


# min_level


def test_the_lowest_level(start: Any, memory: mothtrap.MemoryTransport, log: Any) -> None:
    start(min_level="error", logging_event_level=logging.INFO)
    assert mothtrap.capture_message("x", "warning") is None
    assert mothtrap.capture_exception(boom(), level="info") is None
    assert mothtrap.capture_event({"message": {"formatted": "x"}, "level": "debug"}) is None
    log("tests.shop").warning("low")
    assert mothtrap.capture_message("x", "error") is not None
    assert mothtrap.capture_exception(boom()) is not None
    # The level of the scope is the level of the event.
    with mothtrap.new_scope() as scope:
        scope.set_level("info")
        assert mothtrap.capture_exception(boom()) is None
        scope.set_level("fatal")
        assert mothtrap.capture_message("x", "debug") is not None


@pytest.mark.parametrize("level", ["fatal", "critical", logging.CRITICAL, logging.FATAL])
def test_critical_and_fatal_are_the_same_level(
    start: Any, memory: mothtrap.MemoryTransport, level: Any
) -> None:
    start(min_level=level)
    assert mothtrap.capture_message("x", "critical") is not None
    assert mothtrap.capture_message("x", "fatal") is not None
    assert mothtrap.capture_message("x", "error") is None


def test_a_bad_level_ignores_nothing(
    start: Any, memory: mothtrap.MemoryTransport, lines: list[str]
) -> None:
    start(min_level="eror")
    assert mothtrap.capture_message("x", "debug") is not None
    assert len(lines) == 1
    assert "min_level" in lines[0]


# Bad patterns


@pytest.mark.parametrize("option", ["ignore_messages", "ignore_transactions", "ignore_loggers"])
def test_a_bad_pattern_costs_one_line_and_the_others_stay(
    start: Any, memory: mothtrap.MemoryTransport, lines: list[str], log: Any, option: str
) -> None:
    start(**{option: ["", 7, None, re.compile(b"x"), "good"], "logging_event_level": logging.ERROR})
    assert len(lines) == 4
    assert all(option in line for line in lines)
    with mothtrap.new_scope() as scope:
        scope.set_transaction("bad")
        log("tests.shop").error("bad")
        scope.set_transaction("good")
        log("good").error("good")
    assert len(events(memory)) == 1


@pytest.mark.parametrize("option", ["ignore_messages", "ignore_transactions", "ignore_loggers"])
def test_a_value_that_is_not_a_list_never_throws(
    start: Any, memory: mothtrap.MemoryTransport, lines: list[str], option: str
) -> None:
    start(**{option: 7})
    assert mothtrap.capture_message("x") is not None
    assert len(lines) == 1


def test_one_pattern_needs_no_list(start: Any, memory: mothtrap.MemoryTransport) -> None:
    start(ignore_messages="a, b")
    assert mothtrap.capture_message("a") is not None
    assert mothtrap.capture_message("a, b") is None
    start(ignore_messages=re.compile("^a$"))
    assert mothtrap.capture_message("a") is None


@pytest.mark.parametrize("option", ["ignore_messages", "ignore_transactions", "ignore_loggers"])
def test_bytes_are_one_wrong_value(start: Any, lines: list[str], option: str) -> None:
    start(**{option: b"abc"})
    [line] = lines
    assert "bytes" in line


@pytest.mark.parametrize("rule", ["ValueError", ValueError, "builtins.Exception"])
def test_one_exception_needs_no_list(start: Any, lines: list[str], rule: Any) -> None:
    start(ignore_exceptions=rule)
    assert mothtrap.capture_exception(boom()) is None
    assert mothtrap.capture_exception(SystemExit()) is not None
    assert lines == []


def test_a_wrong_exception_costs_one_line_and_the_others_stay(start: Any, lines: list[str]) -> None:
    class Mixin:
        pass

    class Mixed(Mixin, Exception):
        pass

    wrong = [42, ValueError("secret"), (KeyError, TypeError), "", None, KeyError, Mixin]
    start(ignore_exceptions=wrong)
    assert len(lines) == 5
    assert all("ignore_exceptions" in line and "secret" not in line for line in lines)
    assert mothtrap.capture_exception(boom()) is not None
    assert mothtrap.capture_exception(KeyError()) is None
    assert mothtrap.capture_exception(Mixed()) is None


@pytest.mark.parametrize("value", [42, None])
def test_an_ignore_exceptions_that_is_not_a_list(start: Any, lines: list[str], value: Any) -> None:
    start(ignore_exceptions=value)
    assert mothtrap.capture_exception(boom()) is not None
    assert len(lines) == (value is not None)


@pytest.mark.parametrize(
    ("option", "value"),
    [
        ("scrub_allow", 42),
        ("scrub_allow", [42, "boss_token"]),
        ("scrub_allow", b"boss_token"),
        ("min_level", ["error"]),
        ("min_level", True),
        ("min_level", object()),
        ("ignore_messages", 42),
        ("ignore_transactions", 42),
        ("ignore_loggers", 42),
        ("tags", 42),
        ("tags", ["a"]),
        ("send_exception_properties", "false"),
        ("asyncio_task_errors", "false"),
    ],
)
def test_a_new_option_with_a_wrong_type_keeps_its_default(
    start: Any, memory: mothtrap.MemoryTransport, lines: list[str], option: str, value: Any
) -> None:
    client = start(**{option: value})
    [line] = lines
    assert option in line
    error = ValueError("x")
    vars(error)["field"] = "value"
    mothtrap.capture_exception(error)
    assert "exception" not in only_event(memory)["contexts"]
    assert client.options.asyncio_task_errors is True
    assert client.scrubber.is_sensitive("boss_token") is (value != [42, "boss_token"])


def test_none_is_the_default_of_a_new_option(start: Any, lines: list[str]) -> None:
    names = "scrub_allow min_level ignore_messages ignore_transactions ignore_loggers tags"
    client = start(
        **dict.fromkeys([*names.split(), "send_exception_properties", "asyncio_task_errors"])
    )
    assert mothtrap.capture_message("x") is not None
    assert lines == []
    assert client.options.asyncio_task_errors is True
    assert client.options.send_exception_properties is False


def test_a_rule_that_throws_ignores_nothing(
    start: Any, memory: mothtrap.MemoryTransport, lines: list[str]
) -> None:
    class Meta(type):
        def __instancecheck__(cls, instance: object) -> bool:
            raise RuntimeError("secret")

    class Strange(Exception, metaclass=Meta):
        pass

    start(ignore_exceptions=[Strange])
    assert mothtrap.capture_exception(boom()) is not None
    assert lines == ["[mothtrap] An ignore rule raised RuntimeError."]


# The order of the checks


def test_an_ignored_event_calls_no_code_that_builds_it(
    start: Any, memory: mothtrap.MemoryTransport, monkeypatch: pytest.MonkeyPatch
) -> None:
    client = start(
        ignore_exceptions=[KeyError],
        ignore_messages=["boom"],
        ignore_transactions=["job"],
        min_level="error",
        before_send=lambda event, hint: pytest.fail("before_send ran"),
    )

    def fail(*args: Any, **kwargs: Any) -> Any:
        raise AssertionError("the SDK built the event")

    monkeypatch.setattr(client.events, "base", fail)
    monkeypatch.setattr("mothtrap.client.random.random", fail)
    assert mothtrap.capture_exception(boom()) is None
    assert mothtrap.capture_exception(KeyError()) is None
    assert mothtrap.capture_message("x", "info") is None
    with mothtrap.new_scope() as scope:
        scope.set_transaction("job")
        assert mothtrap.capture_exception(TypeError()) is None
    assert client.state is None


# Why an event did not go out


def test_debug_tells_the_cause_and_no_data(
    start: Any, memory: mothtrap.MemoryTransport, lines: list[str], log: Any
) -> None:
    def causes(capture: Callable[[], object], **options: Any) -> str:
        start(debug=True, **options)
        lines.clear()
        capture()
        [line] = lines
        assert "secret" not in line
        return line

    def exception() -> object:
        return mothtrap.capture_exception(boom("secret"))

    def with_transaction() -> object:
        with mothtrap.new_scope() as scope:
            scope.set_transaction("secret")
            return exception()

    assert "enabled" in causes(exception, enabled=False)
    assert "min_level" in causes(exception, min_level="fatal")
    assert "ignore_exceptions" in causes(exception, ignore_exceptions=["ValueError"])
    assert "ignore_messages" in causes(exception, ignore_messages=["secret"])
    assert "ignore_transactions" in causes(with_transaction, ignore_transactions=["secret"])
    assert "sample_rate" in causes(exception, sample_rate=0)
    assert "before_send" in causes(exception, before_send=lambda event, hint: None)
    assert "ignore_loggers" in causes(
        lambda: log("noisy").error("secret"),
        ignore_loggers=["noisy"],
        logging_event_level=logging.ERROR,
    )
    client = start(debug=True)
    client.add_event_processor(lambda event, hint: None)
    lines.clear()
    exception()
    assert len(lines) == 1
    assert "event processor" in lines[0]


def test_debug_tells_no_loss_for_an_exception_that_went_out(
    start: Any, memory: mothtrap.MemoryTransport, lines: list[str], log: Any
) -> None:
    # The integration of a framework captures the exception, and then the framework logs it.
    start(debug=True, ignore_loggers=["noisy"], logging_event_level=logging.ERROR)
    error = boom()
    mothtrap.capture_exception(error)
    lines.clear()
    log("noisy").error("x", exc_info=error)
    assert lines == []
    log("noisy").error("x", exc_info=boom())
    assert len(lines) == 1
    only_event(memory)


def test_debug_tells_the_pause_the_limit_and_the_refused_key(lines: list[str]) -> None:
    client = mothtrap.init(
        url="https://errors.example.com",
        key="mts_0123456789abcdef0123456789abcdef",
        register_error_handlers=False,
        logging_breadcrumb_level=None,
        logger=lines.append,
        debug=True,
    )
    assert client.state is not None
    changes: list[tuple[Callable[[SendState], None], str]] = [
        (lambda state: state.block(["event"], 60), "rate limit"),
        (lambda state: state.disable("invalid_key"), "refused"),
        (lambda state: state.pause(60), "outage pause"),
    ]
    for change, cause in changes:
        change(client.state)
        lines.clear()
        assert mothtrap.capture_message("secret") is None
        assert len(lines) == 1
        assert cause in lines[0]
        assert "secret" not in lines[0]


def test_debug_tells_why_the_sdk_is_off(lines: list[str], monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("MOTHTRAP_URL", raising=False)
    monkeypatch.delenv("MOTHTRAP_KEY", raising=False)
    key = "mts_0123456789abcdef0123456789abcdef"
    url = "https://errors.example.com"
    cases: dict[str, dict[str, Any]] = {
        "MOTHTRAP_URL or MOTHTRAP_KEY has no value": {"url": url},
        "the URL or the key is not valid": {"url": "ftp://x", "key": key},
        "the option enabled is false": {"url": url, "key": key, "enabled": False},
    }
    for cause, options in cases.items():
        mothtrap.init(register_error_handlers=False, logger=lines.append, debug=True, **options)
        lines.clear()
        assert mothtrap.capture_message("secret") is None
        assert lines == [f"[mothtrap] The SDK did not send 1 event. The cause is that {cause}."]


def test_no_debug_gives_no_line(
    start: Any, memory: mothtrap.MemoryTransport, lines: list[str]
) -> None:
    start(ignore_messages=["boom"])
    mothtrap.capture_exception(boom())
    assert lines == []


# The environment


@pytest.mark.parametrize(
    ("value", "enabled"), [("0", False), ("False", False), ("off", False), ("1", True), ("", True)]
)
def test_the_environment_can_turn_the_sdk_off(
    start: Any,
    memory: mothtrap.MemoryTransport,
    monkeypatch: pytest.MonkeyPatch,
    value: str,
    enabled: bool,
) -> None:
    monkeypatch.setenv("MOTHTRAP_ENABLED", value)
    assert start().is_enabled() is enabled
    # An argument wins, as for the other variables.
    assert start(enabled=not enabled).is_enabled() is not enabled


def test_the_environment_can_turn_debug_on(start: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    assert start().options.debug is False
    monkeypatch.setenv("MOTHTRAP_DEBUG", "true")
    assert start().options.debug is True
    assert start(debug=False).options.debug is False
    monkeypatch.setenv("MOTHTRAP_DEBUG", "0")
    assert start().options.debug is False
    assert start(debug="false").options.debug is False


# The tags


def test_the_tags_go_into_each_event(start: Any, memory: mothtrap.MemoryTransport) -> None:
    start(tags={"service": "billing", "shard": 3, "canary": True, "a": "option", "b": "option"})
    get_global_scope().set_tag("a", "global")
    get_global_scope().set_tag("b", "global")
    with mothtrap.isolation_scope() as scope:
        mothtrap.set_tag("b", "scope")
        mothtrap.capture_message("x")
        scope.clear()
        mothtrap.capture_message("y")
    first, second = events(memory)
    assert first["tags"] == {
        "service": "billing",
        "shard": "3",
        "canary": "true",
        "a": "global",
        "b": "scope",
    }
    assert second["tags"]["service"] == "billing"


def test_the_scrubber_reads_the_tags(start: Any, memory: mothtrap.MemoryTransport) -> None:
    start(tags={"api_token": "abc", "owner": "ana@example.com"})
    mothtrap.capture_message("x")
    assert only_event(memory)["tags"] == {"api_token": "[Filtered]", "owner": "[Filtered]"}


def test_bad_tags_never_throw(
    start: Any, memory: mothtrap.MemoryTransport, lines: list[str]
) -> None:
    class Bad:
        def __str__(self) -> str:
            raise RuntimeError

    start(tags=["x"])
    assert len(lines) == 1
    assert "tags" in lines[0]
    start(tags={"bad": Bad(), "good": "1"})
    mothtrap.capture_message("x")
    assert only_event(memory)["tags"]["good"] == "1"


def test_none_keeps_the_sdk_off(monkeypatch: pytest.MonkeyPatch) -> None:
    # The same as before MOTHTRAP_ENABLED existed.
    monkeypatch.setenv("MOTHTRAP_ENABLED", "1")
    assert (
        mothtrap.init(url="https://e.example.com", key=SERVER_KEY, enabled=None).is_enabled()
        is False
    )


def test_an_empty_url_keeps_the_sdk_off(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("MOTHTRAP_URL", "https://e.example.com")
    monkeypatch.setenv("MOTHTRAP_KEY", SERVER_KEY)
    assert mothtrap.init().is_enabled() is True
    assert mothtrap.init(url="", key="").is_enabled() is False


@pytest.mark.parametrize(
    ("options", "count"), [({"has_threads": 0}, 1), ({"has_threads": 1}, 0), ({}, 0)]
)
def test_uwsgi_with_no_threads_logs_one_line(
    memory: mothtrap.MemoryTransport,
    monkeypatch: pytest.MonkeyPatch,
    options: dict[str, int],
    count: int,
) -> None:
    lines: list[str] = []
    monkeypatch.setitem(sys.modules, "uwsgi", SimpleNamespace(**options))
    mothtrap.init(transport=memory, logger=lines.append)
    assert len([line for line in lines if "enable-threads = true" in line]) == count
    lines.clear()
    mothtrap.init(transport=memory, logger=lines.append, enabled=False)
    assert lines == []


# Rules that no other test needed


@pytest.mark.parametrize("option", ["ignore_messages", "ignore_transactions", "ignore_loggers"])
def test_the_line_about_a_bad_pattern_has_no_value(
    start: Any, lines: list[str], option: str
) -> None:
    start(**{option: [b"secret", re.compile(b"secret"), ["secret"]]})
    assert len(lines) == 3
    assert "secret" not in "".join(lines)


def test_a_wildcard_reads_the_full_text(start: Any) -> None:
    start(ignore_transactions=["job*end"])
    with mothtrap.new_scope() as scope:
        scope.set_transaction("job\nof the end")
        assert mothtrap.capture_message("x") is None


def test_an_exception_gets_one_chance_with_sample_rate(
    start: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    numbers = iter([0.9, 0.1])
    monkeypatch.setattr("mothtrap.client.random.random", lambda: next(numbers))
    start(sample_rate=0.5)
    error = boom()
    assert mothtrap.capture_exception(error) is None
    # For example, the middleware sees the exception after the log line.
    assert mothtrap.capture_exception(error) is None
    assert mothtrap.capture_exception(boom()) is not None


def test_a_transaction_that_fails_costs_only_the_transaction(
    start: Any, memory: mothtrap.MemoryTransport, lines: list[str]
) -> None:
    def fail() -> str:
        raise AttributeError("route")

    start(ignore_transactions=["job"])
    with mothtrap.new_scope() as scope:
        scope.set_transaction_factory(fail)
        assert mothtrap.capture_message("x") is not None
    assert "transaction" not in only_event(memory)
    assert lines == []

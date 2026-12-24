"""Tests of the client and the module functions, with a memory transport."""

from __future__ import annotations

import builtins
import dataclasses
import decimal
import itertools
import json
import os
import pickle
import sys
import uuid
from collections.abc import Callable, Sequence
from types import SimpleNamespace
from typing import Any

import pytest

import mothtrap
from mothtrap import event as event_module
from mothtrap.client import MAX_EVENT_BYTES, Client
from mothtrap.options import build_options
from mothtrap.scrubber import FILTERED
from mothtrap.transport import SendResult

from .conftest import events, only_event, schema


def fail(message: str) -> None:
    raise RuntimeError(message)


class Order:
    def total(self) -> None:
        fail("in a method")


class Boring(Exception):
    pass


needs_exception_groups = pytest.mark.skipif(
    not hasattr(builtins, "ExceptionGroup"), reason="Python 3.10 has no ExceptionGroup."
)


def exception_group(message: str, members: Sequence[BaseException]) -> BaseException:
    """Makes an ExceptionGroup. Python 3.10 has no such class."""
    group_class: Any = builtins.__dict__["ExceptionGroup"]
    group: BaseException = group_class(message, members)
    return group


def test_the_functions_do_nothing_before_init() -> None:
    assert mothtrap.get_client() is None
    assert mothtrap.capture_exception(ValueError("x")) is None
    assert mothtrap.capture_message("x") is None
    assert mothtrap.capture_event({"message": {"formatted": "x"}}) is None
    mothtrap.add_breadcrumb("x")
    mothtrap.set_user({"id": 1})
    assert mothtrap.flush() is True
    assert mothtrap.last_event_id() is None


def test_an_exception_event(sdk: mothtrap.MemoryTransport) -> None:
    try:
        fail("card declined")
    except RuntimeError:
        event_id = mothtrap.capture_exception()
    event = only_event(sdk)
    assert event_id == mothtrap.last_event_id()
    assert event["level"] == "error"
    assert event["platform"] == "python"
    assert event["release"] == "shop@1.0.0"
    assert event["environment"] == "production"
    assert event["contexts"]["runtime"]["version"]
    [exception] = event["exceptions"]
    assert exception["type"] == "RuntimeError"
    assert "module" not in exception
    assert exception["message"] == "card declined"
    assert exception["mechanism"] == {"type": "generic", "handled": True}
    newest = exception["frames"][0]
    assert newest["function"] == "fail"
    assert newest["module"] == "tests.test_client"
    assert newest["file"] == os.path.join("tests", "test_client.py")
    assert newest["context"]["line"].strip() == "raise RuntimeError(message)"
    assert "in_app" not in newest
    assert "vars" not in newest
    assert exception["frames"][1]["function"] == "test_an_exception_event"


def test_a_method_frame_has_the_class(sdk: mothtrap.MemoryTransport) -> None:
    try:
        Order().total()
    except RuntimeError as error:
        mothtrap.capture_exception(error)
    frames = only_event(sdk)["exceptions"][0]["frames"]
    assert frames[1]["function"] == "Order.total"


def test_no_exception_gives_no_event(sdk: mothtrap.MemoryTransport) -> None:
    assert mothtrap.capture_exception() is None
    assert events(sdk) == []


def raise_chain() -> None:
    """Raises ValueError, with the context LookupError, with the cause KeyError."""
    try:
        try:
            try:
                fail("first")
            except RuntimeError:
                raise KeyError("second") from None
        except KeyError as cause:
            raise LookupError("third") from cause
    except LookupError:
        raise ValueError("fourth")  # noqa: B904 - the test needs __context__


def test_a_chain_with_a_cause_and_a_context(sdk: mothtrap.MemoryTransport) -> None:
    try:
        raise_chain()
    except ValueError as error:
        mothtrap.capture_exception(error)
    chain = only_event(sdk)["exceptions"]
    assert [item["type"] for item in chain] == ["ValueError", "LookupError", "KeyError"]
    assert chain[0]["mechanism"] == {"type": "generic", "handled": True, "exception_id": 0}
    assert chain[1]["mechanism"] == {
        "type": "chained",
        "handled": True,
        "source": "__context__",
        "exception_id": 1,
        "parent_id": 0,
    }
    assert chain[2]["mechanism"] == {
        "type": "chained",
        "handled": True,
        "source": "__cause__",
        "exception_id": 2,
        "parent_id": 1,
    }
    assert chain[2]["message"] == "'second'"
    assert all("data" not in item["mechanism"] for item in chain)


def test_the_first_exception_drops_the_tree_fields_of_the_app(
    sdk: mothtrap.MemoryTransport,
) -> None:
    mechanism = {"type": "queue", "handled": False, "parent_id": 3, "source": "x"}
    mothtrap.capture_exception(ValueError("alone"), mechanism={**mechanism, "exception_id": 5})
    try:
        raise LookupError("outer") from KeyError("inner")
    except LookupError as error:
        mothtrap.capture_exception(error, mechanism=mechanism)
    alone, chained = events(sdk)
    assert alone["exceptions"][0]["mechanism"] == {"type": "queue", "handled": False}
    assert chained["exceptions"][0]["mechanism"] == {
        "type": "queue",
        "handled": False,
        "exception_id": 0,
    }
    assert chained["exceptions"][1]["mechanism"]["handled"] is False


def test_a_chain_loop_stops(sdk: mothtrap.MemoryTransport) -> None:
    first = ValueError("a")
    second = ValueError("b")
    first.__cause__ = second
    second.__cause__ = first
    mothtrap.capture_exception(first)
    chain = only_event(sdk)["exceptions"]
    assert [item["mechanism"]["exception_id"] for item in chain] == [0, 1]
    assert chain[1]["mechanism"]["parent_id"] == 0


def test_a_long_chain_keeps_the_first_10_exceptions(sdk: mothtrap.MemoryTransport) -> None:
    errors = [ValueError(f"error {number}") for number in range(15)]
    for newer, older in itertools.pairwise(errors):
        newer.__cause__ = older
    mothtrap.capture_exception(errors[0])
    chain = only_event(sdk)["exceptions"]
    assert [item["message"] for item in chain] == [f"error {number}" for number in range(10)]
    assert [item["mechanism"].get("parent_id") for item in chain] == [None, *range(9)]


def test_a_suppressed_context_gives_one_exception(sdk: mothtrap.MemoryTransport) -> None:
    try:
        try:
            raise KeyError("hidden")
        except KeyError:
            raise ValueError("shown") from None
    except ValueError as error:
        mothtrap.capture_exception(error)
    [exception] = only_event(sdk)["exceptions"]
    assert exception["mechanism"] == {"type": "generic", "handled": True}


@needs_exception_groups
def test_an_exception_group_with_a_cause(sdk: mothtrap.MemoryTransport) -> None:
    group = exception_group("checkout failed", [ValueError("bad card"), TimeoutError("bank")])
    try:
        raise group from ConnectionError("bank down")
    except BaseException as error:
        mothtrap.capture_exception(error, mechanism={"type": "excepthook", "handled": False})
    tree = only_event(sdk)["exceptions"]
    assert [item["type"] for item in tree] == [
        "ExceptionGroup",
        "ValueError",
        "TimeoutError",
        "ConnectionError",
    ]
    assert tree[0]["message"] == "checkout failed (2 sub-exceptions)"
    assert tree[0]["mechanism"] == {
        "type": "excepthook",
        "handled": False,
        "exception_id": 0,
        "is_exception_group": True,
    }
    assert [item["mechanism"] for item in tree[1:]] == [
        {
            "type": "chained",
            "handled": False,
            "source": f"exceptions[{index}]",
            "exception_id": index + 1,
            "parent_id": 0,
        }
        for index in range(2)
    ] + [
        {
            "type": "chained",
            "handled": False,
            "source": "__cause__",
            "exception_id": 3,
            "parent_id": 0,
        }
    ]


@needs_exception_groups
def test_a_nested_group_is_walked_depth_first(sdk: mothtrap.MemoryTransport) -> None:
    member = ValueError("member")
    member.__cause__ = KeyError("member cause")
    inner = exception_group("inner", [member])
    outer = exception_group("outer", [inner, TypeError("last")])
    mothtrap.capture_exception(outer)
    tree = only_event(sdk)["exceptions"]
    found = [
        (
            item["message"],
            item["mechanism"].get("source"),
            item["mechanism"].get("parent_id"),
            item["mechanism"].get("is_exception_group", False),
        )
        for item in tree
    ]
    assert found == [
        ("outer (2 sub-exceptions)", None, None, True),
        ("inner (1 sub-exception)", "exceptions[0]", 0, True),
        ("member", "exceptions[0]", 1, False),
        ("'member cause'", "__cause__", 2, False),
        ("last", "exceptions[1]", 0, False),
    ]


@needs_exception_groups
def test_a_group_adds_each_exception_one_time(sdk: mothtrap.MemoryTransport) -> None:
    same = ValueError("same")
    members: list[BaseException] = [same, same, *(KeyError(n) for n in range(20))]
    mothtrap.capture_exception(exception_group("big", members))
    tree = only_event(sdk)["exceptions"]
    assert len(tree) == 10
    assert [item["mechanism"].get("source") for item in tree[:3]] == [
        None,
        "exceptions[0]",
        "exceptions[2]",
    ]


@needs_exception_groups
def test_a_group_with_no_member_is_still_a_group(sdk: mothtrap.MemoryTransport) -> None:
    group_class = type(exception_group("x", [ValueError("x")]))
    empty_class = type("EmptyGroup", (group_class,), {"exceptions": property(lambda self: ())})
    mothtrap.capture_exception(empty_class("empty", [ValueError("hidden")]))
    [exception] = only_event(sdk)["exceptions"]
    assert exception["mechanism"] == {
        "type": "generic",
        "handled": True,
        "is_exception_group": True,
    }


def test_the_same_exception_object_goes_one_time(sdk: mothtrap.MemoryTransport) -> None:
    error = RuntimeError("once")
    assert mothtrap.capture_exception(error) is not None
    assert mothtrap.capture_exception(error) is None
    client = mothtrap.get_client()
    assert client is not None
    assert client.was_captured(error)
    assert len(events(sdk)) == 1


def test_ignore_exceptions_by_class_and_by_name(memory: mothtrap.MemoryTransport) -> None:
    mothtrap.init(
        transport=memory,
        ignore_exceptions=[KeyError, "tests.test_client.Boring", "PermissionError"],
        register_error_handlers=False,
    )
    mothtrap.capture_exception(KeyError("x"))
    mothtrap.capture_exception(Boring())
    mothtrap.capture_exception(PermissionError())
    mothtrap.capture_exception(ValueError("kept"))
    assert [event["exceptions"][0]["type"] for event in events(memory)] == ["ValueError"]


def test_a_message_with_a_template(sdk: mothtrap.MemoryTransport) -> None:
    mothtrap.capture_message(
        "Order {order} failed for {password}", "warning", {"order": 42, "password": "x"}
    )
    event = only_event(sdk)
    assert event["level"] == "warning"
    assert event["message"] == {
        "formatted": f"Order 42 failed for {FILTERED}",
        "template": "Order {order} failed for {password}",
        "params": [42, FILTERED],
    }


def test_a_message_with_positional_params(sdk: mothtrap.MemoryTransport) -> None:
    client = mothtrap.get_client()
    assert client is not None
    client.capture_message("Hello %s", "info", ["Ana"], formatted="Hello Ana")
    client.capture_message("Plain")
    first, second = events(sdk)
    assert first["message"] == {
        "formatted": "Hello Ana",
        "template": "Hello %s",
        "params": ["Ana"],
    }
    assert second["message"] == {"formatted": "Plain"}


def test_attach_stacktrace(memory: mothtrap.MemoryTransport) -> None:
    mothtrap.init(transport=memory, attach_stacktrace=True, register_error_handlers=False)
    mothtrap.capture_message("With a stack")
    frames = only_event(memory)["stacktrace"]["frames"]
    assert frames[0]["function"] == "test_attach_stacktrace"
    sdk_dir = os.path.dirname(mothtrap.__file__)
    assert all(not frame["abs_path"].startswith(sdk_dir) for frame in frames)


def test_the_scope_data_goes_into_the_event(sdk: mothtrap.MemoryTransport) -> None:
    mothtrap.get_global_scope().set_tag("service", "api")
    mothtrap.set_user(
        {
            "id": 42,
            "email": "ana@example.com",
            "username": "ana",
            "ip_address": "10.0.0.1",
            "data": {"plan": "pro"},
        }
    )
    mothtrap.set_tags({"tenant": "acme", "beta": True})
    mothtrap.set_context("order", {"id": 7})
    mothtrap.set_extra("cart", {"items": 3})
    mothtrap.set_transaction("POST /checkout/{order}")
    mothtrap.set_level("warning")
    mothtrap.add_breadcrumb("Cart loaded", "app", data={"count": 3})
    mothtrap.capture_message("Check")
    event = only_event(sdk)
    assert event["user"] == {"id": 42, "data": {"plan": "pro"}}
    assert event["tags"] == {"service": "api", "tenant": "acme", "beta": "true"}
    assert event["contexts"]["order"] == {"id": 7}
    assert event["extra"] == {"cart": {"items": 3}}
    assert event["transaction"] == "POST /checkout/{order}"
    assert event["level"] == "warning"
    [crumb] = event["breadcrumbs"]
    assert crumb["message"] == "Cart loaded"
    assert crumb["category"] == "app"
    assert crumb["data"] == {"count": 3}


def test_the_user_options_allow_more_fields(memory: mothtrap.MemoryTransport) -> None:
    mothtrap.init(
        transport=memory,
        send_user_email=True,
        send_user_name=True,
        send_user_ip=True,
        register_error_handlers=False,
    )
    user = {
        "id": "u-1",
        "email": "ana@example.com",
        "username": "ana",
        "name": "Ana",
        "ip_address": "10.0.0.1",
    }
    mothtrap.set_user(user)
    mothtrap.capture_message("Check")
    assert only_event(memory)["user"] == user


def test_a_user_with_no_allowed_field_is_removed(sdk: mothtrap.MemoryTransport) -> None:
    mothtrap.set_user({"email": "ana@example.com", "id": True})
    mothtrap.capture_message("Check")
    assert "user" not in only_event(sdk)


def test_fingerprint_and_new_scope(sdk: mothtrap.MemoryTransport) -> None:
    with mothtrap.new_scope() as scope:
        scope.set_fingerprint(["payments", "{{ default }}"])
        scope.set_tag("inside", "yes")
        mothtrap.capture_message("Inside")
    mothtrap.capture_message("Outside")
    inside, outside = events(sdk)
    assert inside["fingerprint"] == ["payments", "{{ default }}"]
    assert inside["tags"] == {"inside": "yes"}
    assert "fingerprint" not in outside
    assert "tags" not in outside


def test_before_send_changes_or_drops_the_event(memory: mothtrap.MemoryTransport) -> None:
    def before_send(event: dict[str, Any], hint: dict[str, Any]) -> dict[str, Any] | None:
        if "exception" in hint:
            return None
        event["tags"] = {"changed": "yes"}
        return event

    mothtrap.init(transport=memory, before_send=before_send, register_error_handlers=False)
    mothtrap.capture_exception(ValueError("dropped"))
    mothtrap.capture_message("Kept")
    assert only_event(memory)["tags"] == {"changed": "yes"}


def test_a_failing_before_send_drops_the_event(memory: mothtrap.MemoryTransport) -> None:
    """The hook can be the code that removes private data."""
    errors: list[str] = []

    def before_send(event: dict[str, Any], hint: dict[str, Any]) -> dict[str, Any] | None:
        raise KeyError(event["message"]["formatted"])

    mothtrap.init(
        transport=memory,
        before_send=before_send,
        logger=errors.append,
        register_error_handlers=False,
    )
    assert mothtrap.capture_message("Private") is None
    assert events(memory) == []
    # The text of the exception can have private data, so the line has only its type.
    assert errors == ["[mothtrap] before_send raised KeyError. The SDK dropped the event."]


def test_a_capture_inside_before_send_does_not_recurse(memory: mothtrap.MemoryTransport) -> None:
    def before_send(event: dict[str, Any], hint: dict[str, Any]) -> dict[str, Any] | None:
        mothtrap.capture_message("Inner")
        return event

    mothtrap.init(transport=memory, before_send=before_send, register_error_handlers=False)
    mothtrap.capture_message("Outer")
    assert [event["message"]["formatted"] for event in events(memory)] == ["Outer"]


def test_event_processors(sdk: mothtrap.MemoryTransport) -> None:
    client = mothtrap.get_client()
    assert client is not None

    def broken(event: dict[str, Any], hint: dict[str, Any]) -> dict[str, Any] | None:
        if event["message"]["formatted"] == "Private":
            raise RuntimeError("broken")
        return event

    def drop(event: dict[str, Any], hint: dict[str, Any]) -> dict[str, Any] | None:
        return None if event["message"]["formatted"] == "Drop" else event

    client.add_event_processor(broken)
    client.add_event_processor(lambda event, hint: {**event, "dist": "7"})
    client.add_event_processor(drop)
    mothtrap.capture_message("Drop")
    assert mothtrap.capture_message("Private") is None
    mothtrap.capture_message("Keep")
    [event] = events(sdk)
    assert event["dist"] == "7"


def test_a_failing_before_breadcrumb_drops_the_breadcrumb(
    memory: mothtrap.MemoryTransport,
) -> None:
    errors: list[str] = []

    def before_breadcrumb(crumb: dict[str, Any], hint: dict[str, Any]) -> dict[str, Any] | None:
        if crumb["message"] == "Private":
            raise KeyError(crumb["message"])
        return crumb

    mothtrap.init(
        transport=memory,
        before_breadcrumb=before_breadcrumb,
        logger=errors.append,
        register_error_handlers=False,
    )
    mothtrap.add_breadcrumb("Private")
    mothtrap.add_breadcrumb("Public")
    mothtrap.capture_message("Event")
    [event] = events(memory)
    assert [crumb["message"] for crumb in event["breadcrumbs"]] == ["Public"]
    assert errors == [
        "[mothtrap] before_breadcrumb raised KeyError. The SDK dropped the breadcrumb."
    ]


def test_before_breadcrumb(memory: mothtrap.MemoryTransport) -> None:
    def before_breadcrumb(crumb: dict[str, Any], hint: dict[str, Any]) -> dict[str, Any] | None:
        if crumb.get("category") == "noise":
            return None
        return {**crumb, "message": "changed"}

    mothtrap.init(
        transport=memory, before_breadcrumb=before_breadcrumb, register_error_handlers=False
    )
    mothtrap.add_breadcrumb("a", "noise")
    mothtrap.add_breadcrumb("b", "app", type="http", level="warning")
    mothtrap.add_breadcrumb("c", "app", type="unknown")
    mothtrap.capture_message("Check")
    crumbs = only_event(memory)["breadcrumbs"]
    assert [(crumb["message"], crumb["type"]) for crumb in crumbs] == [
        ("changed", "http"),
        ("changed", "default"),
    ]
    assert crumbs[0]["level"] == "warning"


def test_max_breadcrumbs(memory: mothtrap.MemoryTransport) -> None:
    mothtrap.init(transport=memory, max_breadcrumbs=2, register_error_handlers=False)
    for number in range(5):
        mothtrap.add_breadcrumb(f"crumb {number}")
    mothtrap.capture_message("Check")
    crumbs = only_event(memory)["breadcrumbs"]
    assert [crumb["message"] for crumb in crumbs] == ["crumb 3", "crumb 4"]


def test_sample_rate_zero_sends_nothing(memory: mothtrap.MemoryTransport) -> None:
    mothtrap.init(transport=memory, sample_rate=0.0, register_error_handlers=False)
    assert mothtrap.capture_message("Dropped") is None
    assert events(memory) == []


def test_a_disabled_client_sends_nothing(memory: mothtrap.MemoryTransport) -> None:
    client = mothtrap.init(transport=memory, enabled=False, register_error_handlers=False)
    assert not client.is_enabled()
    assert mothtrap.capture_message("x") is None
    assert mothtrap.capture_exception(ValueError("x")) is None
    mothtrap.add_breadcrumb("x")
    assert events(memory) == []


def test_no_url_or_key_logs_one_error() -> None:
    errors: list[str] = []
    client = mothtrap.init(logger=errors.append, register_error_handlers=False)
    assert not client.is_enabled()
    assert mothtrap.capture_message("x") is None
    assert errors == [
        "[mothtrap] The SDK has no URL or no key, so it sends nothing. "
        "Set MOTHTRAP_URL and MOTHTRAP_KEY."
    ]


def test_an_unsafe_url_turns_the_sdk_off() -> None:
    errors: list[str] = []
    client = mothtrap.init(
        url="http://errors.example.com",
        key="mts_0123456789abcdef0123456789abcdef",
        logger=errors.append,
        register_error_handlers=False,
    )
    assert not client.is_enabled()
    assert "must start with https://" in errors[0]


def test_a_browser_key_logs_an_error() -> None:
    errors: list[str] = []
    client = mothtrap.init(
        url="https://errors.example.com",
        key="mtp_0123456789abcdef0123456789abcdef",
        logger=errors.append,
        register_error_handlers=False,
    )
    assert client.is_enabled()
    assert "browser key" in errors[0]
    assert (
        repr(client.transport) == "HttpTransport('https://errors.example.com/api/ingest/v1/batch')"
    )


def test_an_old_env_name_logs_a_warning(
    monkeypatch: pytest.MonkeyPatch, memory: mothtrap.MemoryTransport
) -> None:
    errors: list[str] = []
    monkeypatch.setenv("RUSTYBAR_ENVIRONMENT", "staging")
    mothtrap.init(transport=memory, logger=errors.append, register_error_handlers=False)
    assert errors == [
        "[mothtrap] RUSTYBAR_ENVIRONMENT is deprecated. Rename it to MOTHTRAP_ENVIRONMENT."
    ]


def test_include_frame_vars_and_their_scrub(memory: mothtrap.MemoryTransport) -> None:
    mothtrap.init(transport=memory, include_frame_vars=True, register_error_handlers=False)

    def charge(amount: int, password: str) -> None:
        raise ValueError("declined")

    try:
        charge(5, "hunter2")
    except ValueError as error:
        mothtrap.capture_exception(error)
    frame = only_event(memory)["exceptions"][0]["frames"][0]
    assert frame["vars"] == {"amount": 5, "password": FILTERED}


def raise_json_error() -> None:
    json.loads("{")


def test_in_app_rules(memory: mothtrap.MemoryTransport) -> None:
    mothtrap.init(
        transport=memory,
        in_app_include=["tests"],
        in_app_exclude=["tests.helpers"],
        register_error_handlers=False,
    )
    try:
        raise_json_error()
    except ValueError as error:
        mothtrap.capture_exception(error)
    frames = only_event(memory)["exceptions"][0]["frames"]
    by_module = {frame["module"]: frame for frame in frames}
    assert by_module["tests.test_client"]["in_app"] is True
    assert "context" in by_module["tests.test_client"]
    # A frame that matches no entry has no in_app: the server rule applies.
    assert "in_app" not in by_module["json.decoder"]
    assert "context" not in by_module["json.decoder"]


def test_an_exclude_entry_wins(memory: mothtrap.MemoryTransport) -> None:
    mothtrap.init(
        transport=memory,
        in_app_include=["tests", os.path.join(os.getcwd(), "tests") + os.sep],
        in_app_exclude=["tests.test_client"],
        register_error_handlers=False,
    )
    try:
        fail("excluded")
    except RuntimeError as error:
        mothtrap.capture_exception(error)
    newest = only_event(memory)["exceptions"][0]["frames"][0]
    assert newest["function"] == "fail"
    assert newest["in_app"] is False
    assert "context" not in newest


def test_no_rule_gives_no_in_app_and_context_only_for_app_frames(
    sdk: mothtrap.MemoryTransport,
) -> None:
    try:
        raise_json_error()
    except ValueError as error:
        mothtrap.capture_exception(error)
    frames = only_event(sdk)["exceptions"][0]["frames"]
    assert all("in_app" not in frame for frame in frames)
    app = next(frame for frame in frames if frame["module"] == "tests.test_client")
    assert app["function"] == "raise_json_error"
    assert app["context"]["line"].strip() == 'json.loads("{")'
    library = next(frame for frame in frames if frame["module"] == "json.decoder")
    assert "context" not in library


def test_no_context_lines(memory: mothtrap.MemoryTransport) -> None:
    mothtrap.init(transport=memory, context_lines=0, register_error_handlers=False)
    try:
        fail("x")
    except RuntimeError as error:
        mothtrap.capture_exception(error)
    frames = only_event(memory)["exceptions"][0]["frames"]
    assert all("context" not in frame for frame in frames)


def test_the_scrub_covers_free_text(memory: mothtrap.MemoryTransport) -> None:
    # No source lines: the lines of this test hold the secrets as text.
    mothtrap.init(transport=memory, context_lines=0, register_error_handlers=False)
    sdk = memory
    mothtrap.set_tag("session_id", "abc")
    mothtrap.set_tag("note", "mail ana@example.com")
    mothtrap.set_extra("api_key", "secret")
    mothtrap.set_transaction("/reset/a1b2c3d4e5f6a7b8c9d0e1f2a3b4c5d6e7")
    mothtrap.set_user({"id": 1, "data": {"token": "x"}})
    mothtrap.add_breadcrumb(
        "login with password=hunter2", data={"url": "https://x.example/?token=abc"}
    )
    try:
        raise ValueError("Bearer abcdef.123456 refused")
    except ValueError as error:
        mothtrap.capture_exception(error)
    text = json.dumps(only_event(sdk))
    for secret in ("hunter2", "abcdef.123456", "ana@example.com", "token=abc", "a1b2c3d4e5f6"):
        assert secret not in text
    assert '"session_id": "[Filtered]"' in text
    assert '"api_key": "[Filtered]"' in text


def test_the_scrub_can_be_off(memory: mothtrap.MemoryTransport) -> None:
    mothtrap.init(transport=memory, scrub=False, register_error_handlers=False)
    mothtrap.set_extra("password", "visible")
    mothtrap.capture_message("x")
    assert only_event(memory)["extra"] == {"password": "visible"}


def test_the_budget_cuts_the_free_values(sdk: mothtrap.MemoryTransport) -> None:
    mothtrap.set_tag("long", "x" * 300)
    mothtrap.set_tag("k" * 70, "dropped")
    mothtrap.set_transaction("t" * 300)
    mothtrap.set_fingerprint(["a" * 300])
    mothtrap.set_context("big", {str(index): index for index in range(150)})
    mothtrap.capture_message("x")
    event = only_event(sdk)
    assert len(event["tags"]["long"]) == 200
    assert "k" * 70 not in event["tags"]
    assert len(event["transaction"]) == 200
    assert len(event["fingerprint"][0]) == 200
    assert len(event["contexts"]["big"]) == 101


def test_capture_event_cleans_bad_shapes(sdk: mothtrap.MemoryTransport) -> None:
    form = {"Content-Type": "application/x-www-form-urlencoded"}
    mothtrap.capture_event(
        {
            "timestamp": "2026-12-21T10:00:00.000Z",
            "level": "info",
            "platform": "python",
            "message": {"formatted": "Raw"},
            "contexts": "not a dict",
            "fingerprint": [None],
            "breadcrumbs": [{"timestamp": "2026-12-21T10:00:00.000Z", "data": "text"}, "bad"],
            "extra": "text",
            "request": {
                "url": "https://x.example/",
                "body": "password=x",
                "headers": form,
                "query": "token=x",
            },
            "user": {"id": 1, "data": "text"},
        }
    )
    event = only_event(sdk)
    assert "contexts" not in event
    assert "fingerprint" not in event
    assert event["breadcrumbs"] == [
        {"timestamp": "2026-12-21T10:00:00.000Z", "data": {"value": "text"}}
    ]
    assert event["extra"] == {"value": "text"}
    assert event["request"]["body"] == "password=[Filtered]"
    assert event["request"]["query"] == "token=[Filtered]"
    assert event["user"] == {"id": 1}


def test_a_large_event_loses_optional_data(sdk: mothtrap.MemoryTransport) -> None:
    for _ in range(60):
        mothtrap.add_breadcrumb("b" * 8000, data={str(key): "d" * 1000 for key in range(20)})
    mothtrap.set_extra("big", {str(key): "e" * 1000 for key in range(100)})
    mothtrap.capture_message("Large")
    event = only_event(sdk)
    assert len(json.dumps(event)) <= MAX_EVENT_BYTES
    assert len(event["breadcrumbs"]) == 10


def test_an_event_that_stays_too_large_is_dropped(memory: mothtrap.MemoryTransport) -> None:
    errors: list[str] = []
    mothtrap.init(transport=memory, logger=errors.append, register_error_handlers=False)

    def huge(event: dict[str, Any], hint: dict[str, Any]) -> dict[str, Any]:
        event["message"] = {"formatted": "x" * (MAX_EVENT_BYTES + 10)}
        return event

    client = mothtrap.get_client()
    assert client is not None
    client.add_event_processor(huge)
    assert mothtrap.capture_message("x") is None
    assert "larger than 1 MiB" in errors[0]


def test_a_failing_transport_never_raises() -> None:
    errors: list[str] = []

    class Broken:
        def send(self, items: list[dict[str, Any]], sdk: dict[str, Any]) -> list[SendResult]:
            raise RuntimeError("down")

    mothtrap.init(transport=Broken(), logger=errors.append, register_error_handlers=False)
    assert mothtrap.capture_message("x") is not None
    assert mothtrap.flush(2.0)
    assert errors == ["[mothtrap] The transport failed: down"]


def test_the_sdk_object(sdk: mothtrap.MemoryTransport) -> None:
    client = mothtrap.get_client()
    assert client is not None
    client.add_integration("custom")
    client.add_integration("custom")
    mothtrap.capture_message("x")
    mothtrap.flush()
    _, info = sdk.batches[0]
    assert info == {
        "name": "mothtrap.python",
        "version": mothtrap.VERSION,
        "packages": [{"name": "pypi:mothtrap", "version": mothtrap.VERSION}],
        "integrations": ["custom"],
    }
    assert "Client(url=None" in repr(client)


def test_init_twice_replaces_the_client(memory: mothtrap.MemoryTransport) -> None:
    first = mothtrap.init(transport=memory, register_error_handlers=False)
    first.capture_message("Old")
    second = mothtrap.init(transport=memory, register_error_handlers=False)
    assert mothtrap.get_client() is second
    # init() does not wait. The thread of the old client sends the event.
    assert first.join(10)
    assert [event["message"]["formatted"] for event in memory.events] == ["Old"]


def test_close_sends_and_stops(memory: mothtrap.MemoryTransport) -> None:
    mothtrap.init(transport=memory, register_error_handlers=False)
    mothtrap.capture_message("x")
    assert mothtrap.close(2.0)
    assert len(memory.events) == 1
    assert mothtrap.get_client() is None
    assert mothtrap.close() is True


def test_a_client_with_no_worker_flushes_and_closes() -> None:
    client = Client(build_options(enabled=False))
    assert client.flush() is True
    assert client.close() is True


def test_the_events_match_the_schema(memory: mothtrap.MemoryTransport) -> None:
    jsonschema = pytest.importorskip("jsonschema")
    found = schema()
    if found is None:
        pytest.skip("Run scripts/fetch-protocol.sh to get the schema.")
    mothtrap.init(
        transport=memory,
        include_frame_vars=True,
        attach_stacktrace=True,
        send_user_email=True,
        register_error_handlers=False,
    )
    mothtrap.set_user({"id": 7, "email": "ana@example.com"})
    mothtrap.add_breadcrumb("step", "app", data={"n": 1})
    mothtrap.set_context("order", {"id": 7})
    mothtrap.set_fingerprint(["group"])
    try:
        raise_chain()
    except ValueError as error:
        mothtrap.capture_exception(error)
    mothtrap.capture_message("Order {order} failed", "fatal", {"order": 42})
    expected = 2
    if hasattr(builtins, "ExceptionGroup"):
        mothtrap.capture_exception(exception_group("group", [ValueError("a"), KeyError("b")]))
        expected = 3
    mothtrap.flush()
    assert len(memory.events) == expected
    for items, info in memory.batches:
        batch = {"sent_at": "2026-12-21T10:00:00.000Z", "sdk": info, "items": items}
        jsonschema.validate(batch, found)


@pytest.mark.parametrize(
    ("user_id", "sent"),
    [
        (uuid.UUID(int=5), "00000000-0000-0000-0000-000000000005"),
        (decimal.Decimal("7"), "7"),
        ("7", "7"),
        (7, 7),
        ("", None),
        (None, None),
    ],
)
def test_the_id_of_a_user_can_have_other_types(
    memory: mothtrap.MemoryTransport, user_id: Any, sent: Any
) -> None:
    lines: list[str] = []
    mothtrap.init(transport=memory, logger=lines.append, register_error_handlers=False)
    mothtrap.set_user({"id": user_id})
    mothtrap.capture_message("one")
    event = only_event(memory)
    assert event.get("user") == (None if sent is None else {"id": sent})
    assert lines == []


class ObjectId:
    def __str__(self) -> str:
        return "65f0c0ffee"


def test_the_id_of_a_user_can_be_an_object_id(sdk: mothtrap.MemoryTransport) -> None:
    mothtrap.set_user({"id": ObjectId()})
    mothtrap.capture_message("one")
    assert only_event(sdk)["user"] == {"id": "65f0c0ffee"}


@dataclasses.dataclass
class Account:
    id: int
    email: str

    def __str__(self) -> str:
        raise AssertionError("The SDK read the object.")

    __repr__ = __str__


@pytest.mark.parametrize(
    ("make", "name"),
    [
        (lambda: Account(7, "ana@example.com"), "tests.test_client.Account"),
        (lambda: ["ana"], "list"),
        (lambda: b"session", "bytes"),
        (lambda: True, "bool"),
    ],
)
def test_an_id_of_a_user_of_another_type_is_never_sent(
    memory: mothtrap.MemoryTransport, make: Callable[[], Any], name: str
) -> None:
    lines: list[str] = []
    mothtrap.init(
        transport=memory, logger=lines.append, send_user_email=True, register_error_handlers=False
    )
    mothtrap.set_user({"id": make(), "email": "bob@example.com"})
    mothtrap.capture_message("one")
    mothtrap.capture_message("two")
    assert [event["user"] for event in events(memory)] == [{"email": "bob@example.com"}] * 2
    assert lines == [
        f"[mothtrap] The id of the user has the type {name}. The SDK does not send it. "
        "Pass the id, for example `user.id`."
    ]


# The mark on a captured exception


@dataclasses.dataclass(frozen=True)
class FrozenError(Exception):
    code: int


class AnyAttribute(Exception):
    def __getattr__(self, name: str) -> str:
        return name


class NoAttribute(Exception):
    def __getattr__(self, name: str) -> str:
        raise KeyError(name)


@pytest.mark.parametrize("make", [lambda: FrozenError(1), AnyAttribute, NoAttribute])
def test_an_exception_with_its_own_attribute_rules_goes_one_time(
    sdk: mothtrap.MemoryTransport, make: Callable[[], Exception]
) -> None:
    error = make()
    assert mothtrap.capture_exception(error) is not None
    assert mothtrap.capture_exception(error) is None
    only_event(sdk)


def test_a_shared_exception_object_goes_one_time_for_each_request(
    sdk: mothtrap.MemoryTransport,
) -> None:
    shared = ValueError("pool is closed")
    for _ in range(3):
        with mothtrap.isolation_scope():
            assert mothtrap.capture_exception(shared) is not None
            with mothtrap.new_scope():
                assert mothtrap.capture_exception(shared) is None
        # The code around the request, for example a middleware, sees the same error.
        assert mothtrap.capture_exception(shared) is None
    assert len(events(sdk)) == 3


def test_a_dropped_event_leaves_no_mark(memory: mothtrap.MemoryTransport) -> None:
    dropped: list[Any] = []

    def drop_first(event: Any, hint: Any) -> Any:
        dropped.append(event)
        return event if len(dropped) > 1 else None

    mothtrap.init(transport=memory, before_send=drop_first, register_error_handlers=False)
    error = ValueError("one")
    assert mothtrap.capture_exception(error) is None
    assert mothtrap.capture_exception(error) is not None
    only_event(memory)


def test_a_second_capture_does_not_change_the_event(sdk: mothtrap.MemoryTransport) -> None:
    """The first event can be on its way, so ``handled`` never depends on the time."""
    active = mothtrap.get_client()
    assert active is not None
    error = ValueError("one")
    mothtrap.capture_exception(error)
    active.capture_exception(error, mechanism={"type": "excepthook", "handled": False})
    [found] = only_event(sdk)["exceptions"]
    assert found["mechanism"] == {"type": "generic", "handled": True}


def test_an_exception_loses_its_mark_in_another_process(sdk: mothtrap.MemoryTransport) -> None:
    error = ValueError("one")
    mothtrap.capture_exception(error)
    data = pickle.dumps(error)
    assert b"mothtrap." not in data
    assert mothtrap.capture_exception(pickle.loads(data)) is not None  # noqa: S301


def test_a_group_of_the_exceptiongroup_package(
    sdk: mothtrap.MemoryTransport, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Python 3.10 has no groups. anyio then uses this package."""

    class PackageGroup(Exception):
        def __init__(self, message: str, members: Sequence[BaseException]) -> None:
            super().__init__(message)
            self.exceptions = members

    monkeypatch.setattr(event_module, "_BASE_EXCEPTION_GROUP", None)
    package = SimpleNamespace(BaseExceptionGroup=PackageGroup)
    monkeypatch.setitem(sys.modules, "exceptiongroup", package)
    mothtrap.capture_exception(PackageGroup("tasks", [KeyError("cause")]))
    group, member = only_event(sdk)["exceptions"]
    assert group["mechanism"]["is_exception_group"] is True
    assert member["type"] == "KeyError"


def test_api_keys_in_free_text_and_passwords_in_extra(sdk: mothtrap.MemoryTransport) -> None:
    key = "sk_live_" + "a1B2" * 6
    mothtrap.set_extra("broker", {"url": "amqp://app:hunter2@mq/", "note": f"key {key}"})
    mothtrap.set_context("db", {"url": "postgres://app:hunter2@db/x"})
    mothtrap.add_breadcrumb("one", data={"target": "redis://:hunter2@cache/0"})
    mothtrap.capture_exception(ValueError(f"Invalid API Key provided: {key}"))
    event = only_event(sdk)
    assert event["exceptions"][0]["message"] == "Invalid API Key provided: [Filtered]"
    assert event["extra"]["broker"] == {
        "url": "amqp://app:[Filtered]@mq/",
        "note": "key [Filtered]",
    }
    assert "hunter2" not in json.dumps(event)

"""Tests of the options, the serializer, the scrubber, the git reader and the event helpers."""

from __future__ import annotations

import datetime
import enum
import logging
import math
import os
from dataclasses import dataclass
from pathlib import Path

import pytest

from mothtrap import _git
from mothtrap.event import format_time, interpolate, level_from_logging, normalize_level
from mothtrap.options import build_options, is_internal_host, key_problem, url_problem
from mothtrap.scrubber import FILTERED, Scrubber
from mothtrap.serializer import TRUNCATED, cut, safe_repr, serialize

from .conftest import SERVER_KEY

# The options


def test_the_options_read_the_environment(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("MOTHTRAP_URL", "https://errors.example.com")
    monkeypatch.setenv("MOTHTRAP_KEY", SERVER_KEY)
    monkeypatch.setenv("MOTHTRAP_ENVIRONMENT", "staging")
    monkeypatch.setenv("MOTHTRAP_RELEASE", "shop@2.0.0")
    options = build_options()
    assert options.url == "https://errors.example.com"
    assert options.key == SERVER_KEY
    assert options.environment == "staging"
    assert options.release == "shop@2.0.0"
    assert options.deprecated_env == ()


def test_the_options_read_the_old_names_and_remember_them(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("RUSTYBAR_URL", "https://errors.example.com")
    options = build_options()
    assert options.url == "https://errors.example.com"
    assert options.deprecated_env == ("RUSTYBAR_URL",)


def test_an_argument_wins_over_the_environment(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("MOTHTRAP_ENVIRONMENT", "staging")
    assert build_options(environment="local").environment == "local"


def test_the_defaults_send_only_the_address_of_the_personal_data() -> None:
    options = build_options()
    assert options.environment == "production"
    assert not options.send_user_email
    assert not options.send_user_name
    assert options.send_user_ip
    assert options.request_body == "never"
    assert not options.include_frame_vars
    assert options.scrub


def test_the_options_clamp_the_numbers() -> None:
    options = build_options(sample_rate=7, max_breadcrumbs=500, context_lines=-3)
    assert options.sample_rate == 1.0
    assert options.max_breadcrumbs == 100
    assert options.context_lines == 0


def test_an_unknown_option_is_an_error() -> None:
    with pytest.raises(TypeError, match="Unknown Mothtrap options: colour"):
        build_options(colour="red")


def test_a_bad_body_policy_is_an_error() -> None:
    with pytest.raises(ValueError, match="request_body"):
        build_options(request_body="sometimes")


def test_the_options_hide_the_key() -> None:
    options = build_options(key=SERVER_KEY)
    assert SERVER_KEY not in repr(options)
    assert options.safe_dict()["key"] == FILTERED


def test_enabled_reads_text() -> None:
    assert build_options(enabled="false").enabled is False
    assert build_options(enabled="1").enabled is True


def test_lists_read_comma_separated_text() -> None:
    options = build_options(request_headers="X-Tenant, X-Trace", scrub_fields=["pan", ""])
    assert options.request_headers == ("X-Tenant", "X-Trace")
    assert options.scrub_fields == ("pan",)
    assert "x-tenant" in options.allowed_headers()


@pytest.mark.parametrize(
    "url",
    [
        "https://errors.example.com",
        "http://localhost:8000",
        "http://mothtrap:8000",
        "http://mothtrap.internal",
        "http://host.docker.internal",
        "http://app.test",
        "http://127.0.0.1:8787",
        "http://10.1.2.3",
        "http://172.18.0.5:8000",
        "http://192.168.1.10",
        "http://[::1]:8000",
        "http://[fd00::5]:8000",
        "http://[::ffff:10.0.0.1]",
    ],
)
def test_safe_urls(url: str) -> None:
    assert url_problem(url) is None


@pytest.mark.parametrize(
    ("url", "text"),
    [
        ("http://errors.example.com", "must start with https://"),
        ("http://169.254.169.254", "must start with https://"),
        ("http://[fe80::1]", "must start with https://"),
        ("http://0x7f000001", "must start with https://"),
        ("http://2130706433", "must start with https://"),
        ("http://127.1", "must start with https://"),
        ("http://mothtrap.", "must start with https://"),
        ("http://8.8.8.8", "must start with https://"),
        ("ftp://errors.example.com", "must start with https://"),
        ("https://user:secret@errors.example.com", "user info"),
        ("errors.example.com", "not valid"),
        ("", "not valid"),
    ],
)
def test_unsafe_urls(url: str, text: str) -> None:
    problem = url_problem(url)
    assert problem is not None
    assert text in problem


def test_internal_hosts() -> None:
    assert is_internal_host("localhost.")
    assert not is_internal_host("ai.")
    assert not is_internal_host("bad host")
    assert not is_internal_host("[not-an-ip]")
    assert not is_internal_host("127.0.0.1.")


def test_key_problems() -> None:
    assert key_problem(SERVER_KEY) is None
    assert key_problem("rbs_0123456789abcdef0123456789abcdef") is None
    assert "browser key" in (key_problem("mtp_0123456789abcdef0123456789abcdef") or "")
    assert "form" in (key_problem("nope") or "")


# The serializer


class Color(enum.Enum):
    RED = "red"


@dataclass
class Point:
    x: int
    y: int


class BadRepr:
    def __repr__(self) -> str:
        raise RuntimeError("no repr")


def test_the_serializer_keeps_json_values() -> None:
    assert serialize({"a": [1, 2.5, True, None, "x"]}) == {"a": [1, 2.5, True, None, "x"]}


def test_the_serializer_converts_special_values() -> None:
    moment = datetime.datetime(2026, 12, 21, 10, 0, tzinfo=datetime.timezone.utc)
    value = serialize(
        {
            "nan": math.nan,
            "inf": math.inf,
            "minus": -math.inf,
            "big": 2**70,
            "bytes": b"abc",
            "enum": Color.RED,
            "time": moment,
            "point": Point(1, 2),
            "error": ValueError("bad"),
            "set": {1},
            "bad": BadRepr(),
            7: "number key",
        }
    )
    assert value["nan"] == "NaN"
    assert value["inf"] == "Infinity"
    assert value["minus"] == "-Infinity"
    assert value["big"] == str(2**70)
    assert value["bytes"] == "b'abc'"
    assert value["enum"] == "red"
    assert value["time"] == "2026-12-21T10:00:00+00:00"
    assert value["point"] == {"__class": "tests.test_core.Point", "x": 1, "y": 2}
    assert value["error"] == "ValueError: bad"
    assert value["set"] == [1]
    assert value["bad"] == "[tests.test_core.BadRepr]"
    assert value["7"] == "number key"


def test_the_serializer_stops_at_the_budget() -> None:
    deep: object = "leaf"
    for index in range(10):
        deep = {f"level{index}": deep}
    value = serialize({"deep": deep, "long": "x" * 5000, "wide": {str(i): i for i in range(150)}})
    assert len(value["long"]) == 1024
    assert value["long"].endswith("...")
    assert len(value["wide"]) == 101
    assert value["wide"]["..."] == "[50 more keys]"
    walk = value["deep"]
    for _ in range(3):
        walk = next(iter(walk.values()))
    assert next(iter(walk.values())) == TRUNCATED


def test_the_serializer_stops_a_recursion_and_a_huge_list() -> None:
    loop: list[object] = []
    loop.append(loop)
    assert serialize(loop) == ["[Recursion]"]
    value = serialize(list(range(10_000)))
    assert value[-1] == "[9900 more items]"


def test_the_serializer_stops_at_the_node_budget() -> None:
    value = serialize([[index] * 99 for index in range(99)])
    assert TRUNCATED in str(value)


def test_cut_and_safe_repr() -> None:
    assert cut("abcdef", 2) == "ab"
    assert cut("abc", 5) == "abc"
    assert safe_repr(BadRepr()) == "[tests.test_core.BadRepr]"


# The scrubber


@pytest.mark.parametrize(
    "key",
    [
        "password",
        "X-Api-Key",
        "client secret",
        "PHPSESSID",
        "otp_code",
        "user[pin]",
        "code",
        "redis.key",
        "SENTRY_DSN",
    ],
)
def test_sensitive_keys(key: str) -> None:
    assert Scrubber().is_sensitive(key)


@pytest.mark.parametrize(
    "key", ["status_code", "footprint", "design", "cache_key_count", "name", "code.function"]
)
def test_keys_that_are_not_sensitive(key: str) -> None:
    assert not Scrubber().is_sensitive(key)


def test_extra_words() -> None:
    assert Scrubber(["pan"]).is_sensitive("card_pan")


def test_the_scrubber_filters_values_of_sensitive_keys_at_all_depths() -> None:
    value = Scrubber().scrub(
        {"user": {"password": "hunter2", "name": "Ana"}, "list": [{"token": 1}]}
    )
    assert value == {
        "user": {"password": FILTERED, "name": "Ana"},
        "list": [{"token": FILTERED}],
    }


def test_the_scrubber_filters_card_numbers() -> None:
    assert Scrubber().scrub("card 4111 1111 1111 1111 ok") == f"card {FILTERED} ok"
    assert Scrubber().scrub("order 1234567890123") == "order 1234567890123"


@pytest.mark.parametrize(
    ("text", "secret"),
    [
        ("postgres://app:hunter2@db/app", "hunter2"),
        ("key mts_0123456789abcdef0123456789abcdef", "mts_0123456789abcdef0123456789abcdef"),
        ("jwt eyJhbGciOi.eyJzdWIiOi.abc123", "eyJhbGciOi"),
        ("Authorization: Bearer abc.def-123456", "abc.def-123456"),
        ("hash $2b$12$abcdefghijklmnopqrstuvwxyz0123", "abcdefghijklmnopqrstuv"),
        ("hash $argon2id$v=19$m=65536$abc", "m=65536"),
        ("mail ana@example.com", "ana@example.com"),
        ("token=abc123&x=1", "abc123"),
        ('{"password": "hunter2"}', "hunter2"),
        ("password = 'hunter2'", "hunter2"),
    ],
)
def test_the_text_rules(text: str, secret: str) -> None:
    assert secret not in Scrubber().scrub_text(text)


@pytest.mark.parametrize(
    "key",
    [
        "sk_live_" + "a1B2" * 6,
        "rk_test_" + "a1B2" * 6,
        "whsec_" + "a1B2" * 8,
        "sk-ant-" + "a1B2-" * 6,
        "sk-proj-" + "a1B2_" * 6,
        "sk-" + "a1B2" * 12,
        "ghp_" + "a1B2" * 9,
        "github_pat_" + "a1B2_" * 6,
        "AKIA" + "A1B2" * 4,
        "xoxb-" + "12345-" * 4 + "abc",
        "AIza" + "a1B2-" * 7,
        "glpat-" + "a1B2-" * 5,
    ],
)
def test_the_api_keys_of_common_services(key: str) -> None:
    assert Scrubber().scrub_text(f"The key {key}, is not valid.").count(FILTERED) == 1
    assert key[8:] not in Scrubber().scrub_text(f"The key {key}, is not valid.")


def test_the_text_rules_keep_prose() -> None:
    for text in ("task-force sk-learn", "sk_live_ is a prefix", "the highest xoxo", "AKIA"):
        assert Scrubber().scrub_text(text) == text
    assert Scrubber().scrub_text("code: 'E1'") == "code: 'E1'"
    assert Scrubber().scrub_text("") == ""
    assert Scrubber().scrub_text("plain words") == "plain words"


def test_the_url_rules() -> None:
    scrubber = Scrubber()
    url = (
        "https://app:pw@example.com/reset/a1b2c3d4e5f6a7b8c9d0e1f2a3b4c5d6e7/x?token=abc&page=2#top"
    )
    out = scrubber.scrub_url(url)
    assert "pw@" not in out
    assert "/reset/[Filtered]/x" in out
    assert "token=[Filtered]&page=2" in out
    assert out.endswith("#top")
    uuid_path = "/orders/0f8a3c1e-6b2d-4f7a-9c1e-2d3b4a5c6d7e"
    assert scrubber.scrub_path(uuid_path) == uuid_path
    assert scrubber.scrub_query_string("flag&q=ana%40example.com") == "flag&q=[Filtered]"


def test_the_body_rules() -> None:
    scrubber = Scrubber()
    assert scrubber.scrub_body('{"password":"x","a":1}') == '{"password":"[Filtered]","a":1}'
    assert scrubber.scrub_body('{"password": "x", "a": [1') == '{"password": "[Filtered]", "a": [1'
    assert scrubber.scrub_body("password=x&a=1") == "password=[Filtered]&a=1"
    assert scrubber.scrub_body("a b", form=True) == "a b"
    assert scrubber.scrub_body("free text") == "free text"


def test_filter_json_keys_with_nested_values() -> None:
    text = '{"secret": {"a": [1, "}"]}, "token": 5, "ok": "y", "x'
    out = Scrubber().filter_json_keys(text)
    assert out.startswith('{"secret": "[Filtered]", "token": "[Filtered]", "ok": "y"')


def test_scrub_deep_applies_text_rules() -> None:
    assert Scrubber().scrub_deep(["mail ana@example.com", {"pin": 1}, 3]) == [
        f"mail {FILTERED}",
        {"pin": FILTERED},
        3,
    ]


# The git reader


def test_git_reads_a_branch_ref(tmp_path: Path) -> None:
    sha = "0123456789abcdef0123456789abcdef01234567"
    (tmp_path / ".git" / "refs" / "heads").mkdir(parents=True)
    (tmp_path / ".git" / "HEAD").write_text("ref: refs/heads/main\n")
    (tmp_path / ".git" / "refs" / "heads" / "main").write_text(sha + "\n")
    assert _git.commit(str(tmp_path)) == sha
    assert _git.short_commit(str(tmp_path)) == "0123456"
    assert build_options(project_root=str(tmp_path)).release == "0123456"


def test_git_reads_packed_refs_and_a_detached_head(tmp_path: Path) -> None:
    sha = "89abcdef0123456789abcdef0123456789abcdef"
    (tmp_path / ".git").mkdir()
    (tmp_path / ".git" / "HEAD").write_text("ref: refs/heads/dev\n")
    (tmp_path / ".git" / "packed-refs").write_text(f"# pack-refs\n{sha} refs/heads/dev\n")
    assert _git.commit(str(tmp_path)) == sha
    (tmp_path / ".git" / "HEAD").write_text(sha)
    assert _git.commit(str(tmp_path)) == sha


def test_git_reads_a_worktree_file(tmp_path: Path) -> None:
    sha = "fedcba9876543210fedcba9876543210fedcba98"
    real = tmp_path / "real"
    real.mkdir()
    (real / "HEAD").write_text(sha)
    work = tmp_path / "work"
    work.mkdir()
    (work / ".git").write_text(f"gitdir: {os.path.relpath(real, work)}\n")
    assert _git.commit(str(work)) == sha


def test_git_gives_none_with_no_repo(tmp_path: Path) -> None:
    assert _git.commit(str(tmp_path)) is None
    assert _git.commit(None) is None
    (tmp_path / ".git").mkdir()
    (tmp_path / ".git" / "HEAD").write_text("garbage")
    assert _git.commit(str(tmp_path)) is None


# The event helpers


def test_levels() -> None:
    assert normalize_level("WARN") == "warning"
    assert normalize_level("nonsense", "info") == "info"
    assert normalize_level(None) == "error"
    assert normalize_level(logging.CRITICAL) == "critical"
    assert level_from_logging(logging.DEBUG) == "debug"
    assert level_from_logging(logging.INFO) == "info"
    assert level_from_logging(logging.WARNING) == "warning"
    assert level_from_logging(logging.ERROR) == "error"


def test_format_time() -> None:
    assert format_time(0.25) == "1970-01-01T00:00:00.250Z"
    assert format_time().endswith("Z")


def test_interpolate() -> None:
    assert interpolate("Order {order} by {user}", {"order": 42, "user": None}) == "Order 42 by null"
    assert interpolate("Flag {on} {missing}", {"on": True}) == "Flag true {missing}"
    assert interpolate("No braces", {"a": 1}) == "No braces"

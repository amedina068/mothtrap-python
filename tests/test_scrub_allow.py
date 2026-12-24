"""Tests of the key rules of the scrubber, and of the option scrub_allow."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

import mothtrap
from mothtrap.scrubber import FILTERED, Scrubber

from .conftest import only_event

CARD = "4111 1111 1111 1111"
WEB_TOKEN = "eyJhbGciOi.eyJzdWIiOi.abc123"

USUAL_KEYS = """
    author author_id authorId authors authored_by coauthor authority authorName
    token_count tokenCount token_limit tokens_count
    session_minutes sessionMinutes session_count session_lifetime
    country_code countryCode currency_code postal_code zip_code error_code errorCode
    status_code statusCode country[code] error.code sort_key cache_key sort[key] cache.key
    author[name] authored authorship token_lifetime tokens_limit sessions_count session_seconds
    exception.code errors[code] zip[code] postal.code currency[code]
    boarding_pass boardingPass pass_rate passenger compass monkey keyboard design
""".split()  # noqa: SIM905

SECRET_KEYS = """
    auth authorization Authorization proxy-authorization authorize_url authorizer
    authorizacion authorizor authorsecret authorssn authorsession PINs userOTPs token2
    auth_token authToken oauth_token author_token authorToken authors[password]
    access_code accessCode security_code verification_code recovery_code otp_code otpCode
    session session_id sessionId session_key PHPSESSID token tokens access_token
    csrf_token token_count_secret secret_session_minutes
    code key user[code] user.key oauth[code] api_key apiKey
    pass db_pass dbPass DBPass user_pass passphrase cvc cvv card[cvc]
    credential credentials encryption_key license_key private_key privateKey
    SMTPPass userOTPCode coupon[code] pin_code authenticated max_tokens
    creditCard cardNumber userPin pin sid jwt dsn password contraseña clave
""".split()  # noqa: SIM905


# The table is the same for the SDKs in all the languages. Python has no difference.
TABLE = json.loads((Path(__file__).parent / "keys.json").read_text(encoding="utf-8"))


def test_the_table_of_keys_for_all_the_languages() -> None:
    scrubber = Scrubber()
    assert [key for key in TABLE["filtered"] if not scrubber.is_sensitive(key)] == []
    assert [key for key in TABLE["sent"] if scrubber.is_sensitive(key)] == []


@pytest.mark.parametrize("key", USUAL_KEYS)
def test_a_usual_key_is_not_filtered(key: str) -> None:
    assert not Scrubber().is_sensitive(key)


@pytest.mark.parametrize("key", SECRET_KEYS)
def test_a_key_with_a_secret_stays_filtered(key: str) -> None:
    assert Scrubber().is_sensitive(key)


def test_the_parent_tells_what_a_code_and_a_key_are() -> None:
    value = {
        "exception": {"code": "E1"},
        "payment_errors": [{"code": "E2"}],
        "country": {"code": "MX"},
        "sort": {"key": "name"},
        "user": {"code": "1234", "key": "abc"},
        "code": "x",
    }
    assert Scrubber().scrub_deep(value) == {
        "exception": {"code": "E1"},
        "payment_errors": [{"code": "E2"}],
        "country": {"code": "MX"},
        "sort": {"key": "name"},
        "user": {"code": FILTERED, "key": FILTERED},
        "code": FILTERED,
    }
    assert Scrubber(["code"]).scrub_deep({"error": {"code": 1}}) == {"error": {"code": FILTERED}}


def test_scrub_allow_is_an_exact_name() -> None:
    scrubber = Scrubber(allow=["Session-ID", "code"])
    for key in ("session_id", "sessionId", "SESSION-ID", "code"):
        assert not scrubber.is_sensitive(key), key
    for key in ("session_id_token", "my_session_id", "session", "user[code]"):
        assert scrubber.is_sensitive(key), key


def test_scrub_fields_wins_over_scrub_allow() -> None:
    assert Scrubber(["session"], allow=["session_id"]).is_sensitive("session_id")


@pytest.mark.parametrize(
    "secret",
    [
        CARD,
        4111111111111111,
        WEB_TOKEN,
        "Bearer abcdefghijkl",
        "bearer abc.def-123456",
        "ghp_" + "a1" * 20,
        "mts_0123456789abcdef0123456789abcdef",
        "-----BEGIN RSA PRIVATE KEY-----\nMIIEpAIBAAKCAQEA\n-----END RSA PRIVATE KEY-----",
        "postgres://app:hunter2@db/app",
    ],
)
def test_scrub_allow_never_turns_off_the_rules_for_the_values(secret: Any) -> None:
    scrubber = Scrubber(allow=["token"])
    for out in (
        scrubber.scrub({"token": secret}),
        scrubber.scrub_deep({"token": secret}),
        scrubber.scrub_deep({"token": [secret]}),
    ):
        assert FILTERED in str(out)
        for part in ("4111", "eyJ", "abcdef", "a1a1", "MIIE", "hunter2"):
            assert part not in str(out)
    assert scrubber.scrub({"token": "blue"}) == {"token": "blue"}


def test_the_value_rules_apply_to_a_usual_key() -> None:
    # Before, the key rule removed this value.
    assert Scrubber().scrub({"author": "Bearer abc.def-123456"}) == {"author": f"Bearer {FILTERED}"}


def test_a_private_key_in_free_text() -> None:
    key = "-----BEGIN PRIVATE KEY-----\nMIIEvQ\n-----END PRIVATE KEY-----"
    assert Scrubber().scrub_text(f"bad key {key} in the file") == f"bad key {FILTERED} in the file"
    assert Scrubber().scrub_text("-----BEGIN EC PRIVATE KEY-----\nMIIEvQ...") == FILTERED
    public = "-----BEGIN CERTIFICATE-----\nMIIEvQ\n-----END CERTIFICATE-----"
    assert Scrubber().scrub_text(public) == public


def test_a_uuid_is_not_a_card_number() -> None:
    uuid = "bfcb329b-0665-4f50-9416-6426302d4dc1"
    assert Scrubber().scrub_text(f"task {uuid} failed") == f"task {uuid} failed"
    assert Scrubber().scrub(uuid) == uuid
    # The same digits outside a UUID, and a card number next to a UUID.
    assert Scrubber().scrub_text("50-9416-6426302") == FILTERED
    assert Scrubber().scrub_text(f"{uuid}, 4111-1111-1111-1111") == f"{uuid}, {FILTERED}"


def test_scrub_allow_applies_to_each_part_of_the_event(memory: mothtrap.MemoryTransport) -> None:
    mothtrap.init(
        transport=memory,
        register_error_handlers=False,
        scrub_allow="session_id, promo_token",
        include_frame_vars=True,
    )
    promo_token = "SUMMER"
    mothtrap.set_tag("session_id", "s-1")
    mothtrap.set_extra("promo_token", promo_token)
    mothtrap.set_context("shop", {"session-id": "s-1", "token": "t"})
    mothtrap.add_breadcrumb("promo_token=SUMMER token=t", data={"promo_token": "SUMMER"})
    try:
        raise ValueError("no promo_token=SUMMER and token=t")
    except ValueError:
        mothtrap.capture_exception()
    event = only_event(memory)
    assert event["tags"] == {"session_id": "s-1"}
    assert event["extra"] == {"promo_token": "SUMMER"}
    assert event["contexts"]["shop"] == {"session-id": "s-1", "token": FILTERED}
    assert event["breadcrumbs"][0]["message"] == f"promo_token=SUMMER token={FILTERED}"
    assert event["breadcrumbs"][0]["data"] == {"promo_token": "SUMMER"}
    [error] = event["exceptions"]
    assert error["message"] == f"no promo_token=SUMMER and token={FILTERED}"
    assert error["frames"][0]["vars"]["promo_token"] == "SUMMER"


def test_scrub_allow_applies_to_a_message_template(memory: mothtrap.MemoryTransport) -> None:
    mothtrap.init(transport=memory, register_error_handlers=False, scrub_allow=["promo_token"])
    mothtrap.capture_message(
        "Used {promo_token} {token}", params={"promo_token": "A", "token": "B"}
    )
    assert only_event(memory)["message"]["formatted"] == f"Used A {FILTERED}"


@pytest.mark.parametrize(
    "value",
    [
        {"error": {"code": "E1"}, "user": {"code": "1234"}},
        {"pin": 1234, "token_count": 5, "password": None},
        [{"country": {"code": "MX"}}, {"api_key": ["a", "b"]}],
        {"text": "from a@example.com", "inner": json.dumps({"pin": 1})},
    ],
)
def test_the_json_text_of_a_value_gets_the_same_rules(value: Any) -> None:
    scrubber = Scrubber()
    out = json.loads(scrubber.scrub_deep({"payload": json.dumps(value)})["payload"])
    assert out == scrubber.scrub_deep({"payload": value})["payload"]
    assert FILTERED in str(out)


def test_a_json_text_with_no_secret_stays_the_same() -> None:
    for text in ('{ "a":  1, "b": [1.0, 1e3] }', "[1] The first note", "{not json", "[]", ""):
        assert Scrubber().scrub_deep(text) == text


def test_a_json_text_with_too_many_levels() -> None:
    for text in ("[" * 5000 + "]" * 5000, '{"a":' * 900 + '{"password": "hunter2"}' + "}" * 900):
        assert "hunter2" not in Scrubber().scrub_deep(text)
        assert "hunter2" not in Scrubber().scrub_body(text)

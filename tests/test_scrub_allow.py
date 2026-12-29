"""Tests of the key rules of the scrubber, and of the option scrub_allow."""

from __future__ import annotations

import itertools
import json
import logging
import re
import time
from pathlib import Path
from typing import Any
from urllib.parse import quote

import pytest

import mothtrap
from mothtrap.scrubber import FILTERED, Scrubber
from mothtrap.serializer import cut

from .conftest import ROOT, events, only_event

CARD = "4111 1111 1111 1111"
RANDOM = "Zq7Rk2Lm9Xp4Vt8Bn3Hs6Wd1"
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
    oauth[code] api_key apiKey
    pass db_pass dbPass DBPass user_pass passphrase cvc cvv card[cvc]
    credential credentials encryption_key license_key private_key privateKey
    SMTPPass userOTPCode pin_code authenticated
    creditCard cardNumber userPin pin sid jwt dsn password contraseña clave
""".split()  # noqa: SIM905


# The table is the same for the SDKs in all the languages. Python has no difference.
TABLE = json.loads((Path(__file__).parent / "keys.json").read_text(encoding="utf-8"))


def test_the_table_of_keys_for_all_the_languages() -> None:
    scrubber = Scrubber()
    # The value of these keys tells if it is a secret.
    unclear = [key for key in TABLE["filtered"] if not scrubber.is_sensitive(key)]
    assert unclear == ["max_tokens", "cvc_check"]
    assert scrubber.scrub_deep(dict.fromkeys(unclear, RANDOM)) == dict.fromkeys(unclear, FILTERED)
    assert [key for key in TABLE["sent"] if scrubber.is_sensitive(key)] == []


USUAL_SHORT_WORDS = """
    className classname CLASSNAME class_name businessName processName accessNumber passName
    witnessName goodsName goodsname fieldsName fieldsname recordsNumber adsNumber kidsName
    board_sn accessnumber fieldsnumber classnotes witnesskey carelessness cssName rssName
    authentic isAuthentic authenticityScore possession possessions ballPossession
    assessId assessID assess_id riskAssessId
    secretary secretaries secretaryName secretary_id secretaria secretarias secretario
    secretarios secretariat secretariats subsecretaria secretaria[nombre]
""".split()  # noqa: SIM905

SECRET_SHORT_WORDS = """
    ssn SSN user_ssn userSsn userSSN userssn user[ssn] user.ssn last4ssn ssn2 userssn2 ssnlast4
    ssn_last4 ssnhash ssnNumber SSNumber SSNo SSNs user_ssns userssns authorssn
    userssnlast4 customerssnnumber patientssnhash USERSSNENCRYPTED mysqldsnurl
    customerssnid DBSSNID
    dsn DSN DSNs databaseDsn mysqldsn dbdsn dsnurl dsnUrl db[dsn] db_dsn dsn2 boardsn dsname
    auth authentication authenticated authentification authenticity_token
    session pos_session posSession possession_token sessid PHPSESSID assess_session
    CANVASSESSID atlassessid riskassessid
    secret secretary_token secretaryToken secretaria_password secretaria[clave] secretaryname
    secretariado secretAries secretarypin
""".split()  # noqa: SIM905


def test_the_short_words_in_a_key() -> None:
    scrubber = Scrubber()
    assert [key for key in USUAL_SHORT_WORDS if scrubber.is_sensitive(key)] == []
    assert [key for key in SECRET_SHORT_WORDS if not scrubber.is_sensitive(key)] == []
    assert scrubber.scrub_text("className='row' ssn='row'") == "className='row' ssn='[Filtered]'"


@pytest.mark.parametrize("key", USUAL_KEYS)
def test_a_usual_key_is_not_filtered(key: str) -> None:
    assert not Scrubber().is_sensitive(key)


@pytest.mark.parametrize("key", SECRET_KEYS)
def test_a_key_with_a_secret_stays_filtered(key: str) -> None:
    assert Scrubber().is_sensitive(key)


@pytest.mark.parametrize("key", ["code", "key", "user[code]", "user.key", "coupon[code]", "Code"])
def test_the_value_of_a_code_or_a_key_tells_if_it_is_a_secret(key: str) -> None:
    scrubber = Scrubber()
    for value in ("E1", "MX", 1234, "order-42", "users.index", None):
        assert scrubber.scrub_deep({key: value}) == {key: value}
    for secret in (RANDOM, [RANDOM]):
        assert scrubber.scrub_deep({key: secret}) == {key: FILTERED}
    # In a request, it can be a code of one use.
    assert scrubber.scrub_input({key: "1234"}) == {key: FILTERED}


@pytest.mark.parametrize("word", ["sig", "otp", "pin", "sid", "pass", "clave"])
def test_a_short_word_with_mixed_case_is_filtered(word: str) -> None:
    scrubber = Scrubber()
    for cases in itertools.product((str.lower, str.upper), repeat=len(word)):
        mixed = "".join(case(letter) for case, letter in zip(cases, word, strict=True))
        for key in (mixed, f"user.{mixed}", f"user[{mixed}]"):
            assert scrubber.is_sensitive(key), key
        if word in ("sig", "otp", "pin", "sid"):
            assert scrubber.is_sensitive(f"x-{mixed}")
            assert scrubber.is_sensitive(f"user_{mixed}_2")


def test_a_plural_in_capitals_is_filtered() -> None:
    for key in ("PINs", "userPINs", "userOTPs"):
        assert Scrubber().is_sensitive(key)


LONG = """
    password passwd pwd secret token api_key apikey access_key auth credentials cookie session csrf
    xsrf signature jwt bearer credential passphrase passcode cvv private_key encryption_key
""".split()  # noqa: SIM905
SHORT = ("sig", "otp", "pin", "sid", "pass", "cvc", "dsn", "jwt")


@pytest.mark.parametrize("word", [*LONG, *SHORT])
def test_a_usual_word_never_hides_a_secret_word_after_it(word: str) -> None:
    scrubber = Scrubber()
    for usual in ("author", "authors", "authored", "coauthor"):
        assert scrubber.is_sensitive(usual + word)
    for key in (f"author_{word}", f"author_{word}2"):
        assert scrubber.is_sensitive(key)


def test_a_number_of_tokens_is_only_at_the_end() -> None:
    scrubber = Scrubber()
    assert not scrubber.is_sensitive("token_count")
    assert not scrubber.is_sensitive("usage[token_count]")
    for key in ("token_count_raw", "session_limit_id", "token_counter", "token_seconds.value"):
        assert scrubber.is_sensitive(key)


@pytest.mark.parametrize("key", ["authorspin"])
def test_a_secret_word_next_to_a_usual_word(key: str) -> None:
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
    assert Scrubber().scrub_deep(value) == value
    assert Scrubber().scrub_input(value) == {
        **value,
        "user": {"code": FILTERED, "key": FILTERED},
        "code": FILTERED,
    }
    assert Scrubber(["code"]).scrub_deep({"error": {"code": 1}}) == {"error": {"code": FILTERED}}


def test_scrub_allow_is_an_exact_name() -> None:
    scrubber = Scrubber(allow=["Session-ID", "code"])
    for key in ("session_id", "sessionId", "SESSION-ID", "code"):
        assert not scrubber.is_sensitive(key), key
    for key in ("session_id_token", "my_session_id", "session"):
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
        scrubber.scrub_deep({"token": secret}),
        scrubber.scrub_deep({"token": secret}),
        scrubber.scrub_deep({"token": [secret]}),
    ):
        assert FILTERED in str(out)
        for part in ("4111", "eyJ", "abcdef", "a1a1", "MIIE", "hunter2"):
            assert part not in str(out)
    assert scrubber.scrub_deep({"token": "blue"}) == {"token": "blue"}


def test_the_value_rules_apply_to_a_usual_key() -> None:
    # Before, the key rule removed this value.
    assert Scrubber().scrub_deep({"author": "Bearer abc.def-123456"}) == {
        "author": f"Bearer {FILTERED}"
    }


def test_a_private_key_in_free_text() -> None:
    key = "-----BEGIN PRIVATE KEY-----\nMIIEvQ\n-----END PRIVATE KEY-----"
    assert Scrubber().scrub_text(f"bad key {key} in the file") == f"bad key {FILTERED} in the file"
    assert Scrubber().scrub_text("-----BEGIN EC PRIVATE KEY-----\nMIIEvQ...") == FILTERED
    public = "-----BEGIN CERTIFICATE-----\nMIIEvQ\n-----END CERTIFICATE-----"
    assert Scrubber().scrub_text(public) == public


@pytest.mark.parametrize("first", [1766570000000, 1766570000000000])
def test_a_time_is_not_a_card_number(first: int) -> None:
    scrubber = Scrubber()
    for number in range(first, first + 100):
        assert scrubber.scrub_text(f"at {number}") == f"at {number}"
        assert scrubber.scrub_deep(f"[{number}]") == f"[{number}]"
        assert scrubber.scrub_deep({"token_count": number}) == {"token_count": number}
    assert scrubber.scrub_text("order 0000000000000000") == "order 0000000000000000"


@pytest.mark.parametrize("before", ["0 ", "1 ", "10-", "0 1 "])
def test_a_card_number_after_a_small_number(before: str) -> None:
    assert Scrubber().scrub_text(f"{before}{CARD}") == before + FILTERED


def test_a_date_with_a_time_is_not_a_card_number() -> None:
    scrubber = Scrubber()
    for number in range(100):
        text = f"2026-12-24 1020304{number:02}"
        assert scrubber.scrub_text(text) == text
        assert scrubber.scrub_text(str(20261224102030 + number)) == str(20261224102030 + number)
    # The date does not hide the card number after it.
    assert scrubber.scrub_text(f"2026-12-24 {CARD}") == f"2026-12-24 {FILTERED}"


NESTED = json.dumps(
    {"id": 7, "body": json.dumps({"pin": "x1", "in": json.dumps({"password": "x2"})})}
)
LOG_TEXTS = [
    ('got "password":"hunter2" ok', f'got "password":"{FILTERED}" ok'),
    ("got password=hunter2 ok", f"got password={FILTERED} ok"),
    ("got password: hunter2 ok", f"got password: {FILTERED} ok"),
    ("X-Api-Key: a1b2c3d4, id 7", f"X-Api-Key: {FILTERED}, id 7"),
    ("token: 0a1b2c3d4e5f6a7b8c", f"token: {FILTERED}"),
    (
        r"got {\"password\":\"a\\\"b\", \"id\":\"7\"}",
        rf"got {{\"password\":\"{FILTERED}\", \"id\":\"7\"}}",
    ),
    (r"cut {\"password\": \"hunter2", rf"cut {{\"password\": \"{FILTERED}"),
    (f"got {NESTED}", f"got {NESTED}".replace("x1", FILTERED).replace("x2", FILTERED)),
    (r"GET https:\/\/u:hunter2@host\/a", rf"GET https:\/\/{FILTERED}@host\/a"),
    (r"GET https:\\/\\/u:hunter2@host", rf"GET https:\\/\\/{FILTERED}@host"),
]


@pytest.mark.parametrize(("text", "expected"), LOG_TEXTS)
def test_a_log_line_and_an_exception_message_obey_the_key_rules(
    text: str, expected: str, memory: mothtrap.MemoryTransport
) -> None:
    mothtrap.init(transport=memory, logging_event_level=logging.ERROR)
    logger = logging.getLogger("app.text")
    logger.warning(text)
    logger.error("%s", text)
    try:
        raise ValueError(text)
    except ValueError as error:
        mothtrap.capture_exception(error)
    logged, raised = events(memory)
    assert logged["message"]["formatted"] == expected
    assert [crumb["message"] for crumb in raised["breadcrumbs"]] == [expected]
    assert raised["exceptions"][0]["message"] == expected


@pytest.mark.parametrize(
    "text",
    [
        "The password: please enter a new one",
        "Invalid password: too short",
        "Unexpected token: name42 on line 7",
        "secret: maximum 100 characters",
        "error code: 5, sort key: name1234",
        r"C:\"dir\" and \"author\":\"Ann\" and \"status_code\":\"500\"",
    ],
)
def test_usual_text_stays_the_same(text: str) -> None:
    assert Scrubber().scrub_text(text) == text


@pytest.mark.parametrize(
    "part",
    [
        "password: a",
        "password:" + "a" * 50,
        "a:",
        "password",
        r"\"password\":\"",
        r"\"password\"",
        r"\"a\":\"b",
        "\\",
        ":\\/",
        r"https:\/\/u:",
        r":\/\/a:b",
        "2026-",
        "1 ",
        "0",
        '"a',
    ],
)
def test_the_text_rules_read_a_long_text_a_fixed_number_of_times(part: str) -> None:
    text = part * (200_000 // len(part))
    scrubber = Scrubber()

    def is_fast() -> bool:
        started = time.process_time()
        scrubber.scrub_text(text)
        scrubber.scrub_deep("[" + json.dumps(text) + "]")
        return time.process_time() - started < 5

    # Other programs on the computer also make the process slow.
    assert any(is_fast() for _ in range(3))


def test_a_uuid_is_not_a_card_number() -> None:
    uuid = "bfcb329b-0665-4f50-9416-6426302d4dc1"
    assert Scrubber().scrub_text(f"task {uuid} failed") == f"task {uuid} failed"
    assert Scrubber().scrub_deep(uuid) == uuid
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
        {"error": {"code": "E1"}, "user": {"otp": "1234"}},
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


PEM = ["-----BEGIN RSA PRIVATE KEY-----", "MIIEowIBAAKCAQEA0vx7", "-----END RSA PRIVATE KEY-----"]


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        ({"pan": 4111111111111111}, {"pan": FILTERED}),
        ([4111111111111111, 4111111111111111.0], [FILTERED, FILTERED]),
        ({"john@example.com": "bounced"}, {FILTERED: "bounced"}),
        ({"https://u:hunter2pw@db": 1}, {f"https://{FILTERED}@db": 1}),
        ({"sk_live_abcdefghijklmnop1234": {"uses": 2}}, {FILTERED: {"uses": 2}}),
        ({"4111-1111-1111-1111": 1}, {FILTERED: 1}),
        ({WEB_TOKEN: 1}, {FILTERED: 1}),
        (PEM, [FILTERED]),
        ({"lines": PEM, "id": 7}, {"lines": [FILTERED], "id": 7}),
        ({"body": json.dumps({"n": 4111111111111111})}, {"body": f'{{"n": {FILTERED}}}'}),
    ],
)
def test_the_value_rules_apply_to_the_full_json_text(value: Any, expected: Any) -> None:
    scrubber = Scrubber()
    text = json.dumps(value)
    assert json.loads(scrubber.scrub_body(text)) == expected
    # In a value, the text keeps its form. A number that goes away gets no quotes.
    for out in (scrubber.scrub_deep(text), scrubber.scrub_deep({"payload": text})["payload"]):
        assert json.loads(with_quotes(out)) == expected


def with_quotes(text: str) -> str:
    """The JSON text with a string in the place of each number that the rules filtered."""
    return re.sub(rf'(?<!\\": )(?<=[ \[]){re.escape(FILTERED)}(\.0)?', f'"{FILTERED}"', text)


@pytest.mark.parametrize(
    "value",
    [
        [*PEM[:2], "the end is missing"],
        {"first": {"line": PEM[0]}, "rest": PEM[1:]},
        {"note": json.dumps(PEM[:2])},
    ],
)
def test_a_private_key_that_the_json_text_cuts(value: Any) -> None:
    out = Scrubber().scrub_deep(json.dumps(value))
    assert "MIIE" not in out
    assert FILTERED in out


def test_a_json_text_keeps_the_usual_keys_when_a_value_is_filtered() -> None:
    value = {
        "author": "Ann",
        "author_id": 7,
        "country": {"code": "MX"},
        "country.code": "MX",
        "status_code": 500,
        "token_count": 12,
        "url": "https://example.com",
        "handle": "@ann",
        "paid_at": 1766570000003,
    }
    both = {**value, "pan": 4111111111111111, "john@example.com": 1}
    assert json.loads(with_quotes(Scrubber().scrub_deep(json.dumps(both)))) == {
        **value,
        "pan": FILTERED,
        FILTERED: 1,
    }


def test_a_json_text_with_the_same_key_two_times() -> None:
    out = Scrubber().scrub_deep('{"a":"password=hunter2pw","a":"ok"}')
    assert "hunter2pw" not in out
    out = Scrubber().scrub_deep('{"a@example.com":1,"b@example.com":2}')
    assert out == f'{{"{FILTERED}":1,"{FILTERED}":2}}'


def test_a_json_text_with_too_many_levels() -> None:
    for text in ("[" * 5000 + "]" * 5000, '{"a":' * 900 + '{"password": "hunter2"}' + "}" * 900):
        assert "hunter2" not in Scrubber().scrub_deep(text)
        assert "hunter2" not in Scrubber().scrub_body(text)


USUAL_MESSAGES = (ROOT / "tests" / "usual_messages.txt").read_text(encoding="utf-8").splitlines()


def test_a_usual_message_keeps_its_text() -> None:
    assert len(USUAL_MESSAGES) == 146
    scrubber = Scrubber()
    changed = [text for text in USUAL_MESSAGES if scrubber.scrub_text(text) != text]
    # Only a value in quotes or after "=" can change.
    assert [text for text in changed if '": "' not in text and "=" not in text] == [
        '{"password":["The password field is required."]}',
        # An email address.
        "E11000 duplicate key error collection: app.users index: email_1 "
        'dup key: { email: "a@b.co" }',
        "E11000 duplicate key error collection: app.sessions index: token_1 "
        'dup key: { token: "abc" }',
    ]


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("password: hunter2", "password: [Filtered]"),
        ("DB_PASSWORD: hunter2, next", "DB_PASSWORD: [Filtered], next"),
        ("token: abcdefgh12345678", "token: [Filtered]"),
        ("token: abc123", None),
        ("password: 12345678", None),
        ("max_tokens: 4096", None),
        ("Authorization: Basic dXNlcjpwYXNz tail", "Authorization: Basic [Filtered] tail"),
        ("Authorization: abc123", "Authorization: [Filtered]"),
        ("Authorization: Bearer abc123", "Authorization: Bearer [Filtered]"),
        ("Authorization: Basic realm", None),
        ("Authorization: Bearer [Filtered]", None),
        ("authorization: abcdefghijklmnop", "authorization: [Filtered]"),
        (
            "map[Cookie:[a=1; b=xyz] X-Api-Key:[k1]]",
            "map[Cookie:[[Filtered]] X-Api-Key:[[Filtered]]]",
        ),
        ("Cookie: a=1; b=xyz\nnext", "Cookie: [Filtered]\nnext"),
        ("Set-Cookie: sid=abc; Path=/; HttpOnly", "Set-Cookie: [Filtered]; HttpOnly"),
        ("-H 'X-Api-Key: 123456' https://a.test", "-H 'X-Api-Key: [Filtered]' https://a.test"),
        ("X-Api-Key: missing", None),
    ],
)
def test_a_name_and_a_value_with_no_quotes(text: str, expected: str | None) -> None:
    scrubber = Scrubber()
    out = scrubber.scrub_text(text)
    assert out == (expected or text)
    assert scrubber.scrub_text(out) == out


def test_scrub_allow_applies_to_a_header_in_a_text() -> None:
    assert Scrubber(allow=("cookie",)).scrub_text("Cookie: a=1") == "Cookie: a=1"


STARTS = (
    'password="',
    "password=",
    "password: ",
    '\\"password\\":\\"',
    "Authorization: ",
    "Cookie: ",
)
RUNS = (
    "\\",
    '"',
    "'",
    "[",
    "]",
    "{",
    " ",
    "1",
    "a",
    ";",
    "a=1;",
    '\\"',
    "password: ",
    "Cookie: ",
    "a=",
    'a="',
    "a='b=",
    "url=https://a/?",
    '\\"a\\":\\"',
    'a=\\"b"',
    'password=\\"',
    "a=b&",
    "'a': ",
)


@pytest.mark.parametrize("start", STARTS)
def test_the_time_of_the_text_rules_is_linear(start: str) -> None:
    scrubber = Scrubber()

    def cost(run: str, size: int) -> float:
        text = start + run * (size // len(run))
        times = []
        for _ in range(3):
            began = time.process_time()
            scrubber.scrub_text(text)
            times.append(time.process_time() - began)
        return min(times)

    for run in RUNS:
        # A rule that reads a run again for each character needs 16 times the time.
        # Another program can make one measurement slow, but not each one.
        assert any(cost(run, 64_000) < 10 * cost(run, 16_000) + 0.05 for _ in range(3)), run


@pytest.mark.parametrize("start", ["", '{"', "https://a/?"])
@pytest.mark.parametrize("run", ["A", "As", "aA", "a", "_", ".", "1"])
def test_the_time_of_a_long_name_of_a_key_is_linear(start: str, run: str) -> None:
    scrubber = Scrubber()

    def cost(end: str, size: int) -> float:
        text = start + run * (size // len(run)) + end
        times = []
        for _ in range(3):
            began = time.process_time()
            scrubber.scrub_text(text)
            scrubber.scrub_url(text)
            scrubber.scrub_deep({text: {"code": 1}})
            times.append(time.process_time() - began)
        return min(times)

    for end in ("", "=1", '":1}', "1", '1":{"code":1}}'):
        # A linear rule needs 8 times the time, and a quadratic rule needs 64 times.
        assert any(cost(end, 16_000) < 20 * cost(end, 2_000) + 0.05 for _ in range(3)), end


# A value of a usual key can have a secret

SECRET_URL = "https://x.test/v1?api_key=SECRET1&password=hunter2"
CLEAN_URL = f"https://x.test/v1?api_key={FILTERED}&password={FILTERED}"


@pytest.mark.parametrize(
    "form",
    [
        "401, message='Unauthorized', url='{}'",
        'call(url="{}", timeout=5)',
        'body {{"url": "{}", "n": 1}}',
        "{{'a': {{'url': '{}'}}}}",
        "url={} failed",
        "url = {}",
        "url: '{}'",
        "url=URL('{}')",
        "next=https://a.test/?next={}",
        "say='call url=\"{}\"'",
    ],
)
def test_the_rules_read_the_value_of_a_usual_key(form: str) -> None:
    scrubber = Scrubber()
    assert scrubber.scrub_text(form.format(SECRET_URL)) == form.format(CLEAN_URL)
    assert scrubber.scrub_text(form.format(CLEAN_URL)) == form.format(CLEAN_URL)
    assert scrubber.scrub_text(form.format("https://x.test/?a=b")) == form.format(
        "https://x.test/?a=b"
    )


@pytest.mark.parametrize("levels", [1, 2, 3])
def test_the_rules_read_a_url_of_json_in_json(levels: int) -> None:
    def pack(text: str) -> str:
        for _ in range(levels):
            text = json.dumps({"url": text})
        return "body " + text

    # Each quote keeps its backslashes, so the text is still JSON.
    assert Scrubber().scrub_text(pack(SECRET_URL)) == pack(CLEAN_URL)


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("a=b=c=password=SECRET1", f"a=b=c=password={FILTERED}"),
        ("msg=\"password='a b'\" n=1", f"msg=\"password='{FILTERED}'\" n=1"),
        ('{"q": "password=\\"a b\\" c"}', f'{{"q": "password=\\"{FILTERED}\\" c"}}'),
        ('{"q": "password=\\"a b', f'{{"q": "password=\\"{FILTERED}'),
        ("title='a=b' name='x=5'", None),
        ("path='C:\\dir\\' n=1", None),
    ],
)
def test_a_secret_in_the_value_of_a_usual_key(text: str, expected: str | None) -> None:
    assert Scrubber().scrub_text(text) == (expected or text)


@pytest.mark.parametrize(
    ("text", "clean"),
    [
        # An empty secret at the end of a quoted value does not take the quote.
        (
            'GET url="https://h/r?token=" password="hunter2"',
            'GET url="https://h/r?token=" password="{}"',
        ),
        (
            '{"url":"https://h/?token=","password":"hunter2"}',
            '{"url":"https://h/?token=","password":"{}"}',
        ),
        (
            "call(url='https://h/?token=', secret='hunter2')",
            "call(url='https://h/?token=', secret='{}')",
        ),
        ('say "url=/?token=" password="hunter2"', 'say "url=/?token=" password="{}"'),
        (r'"{\"url\":\"/?token=\",\"a\":\"b\"}"', r'"{\"url\":\"/?token=\",\"a\":\"b\"}"'),
        # A quote with fewer backslashes ends a value with no end of its own.
        (r'Login failed: password=\"hunter2" (500)', r'Login failed: password=\"{}" (500)'),
        (
            r'got "{\"user\":\"ana\",\"password\":\"hunter2" (status 500)',
            r'got "{\"user\":\"ana\",\"password\":\"{}',
        ),
        (r"log=login password=\"hunter2", r"log=login password=\"{}"),
        # Another quote in the value, or a missing quote around it.
        (r'"{\"password\":\"hun"ter2\"}"', r'"{\"password\":\"{}\"}"'),
        # With no end of its own, the value can be all the rest of the text.
        (r'body "{\"token\":\"abc" with password hunter2', r'body "{\"token\":\"{}'),
        # The rules for "key: value" read the text before the value of a usual key is a text.
        ('msg="password=secret: hunter2x"', 'msg="password={}"'),
        ('url="https://h/r?token=secret: ter2x9abc"', 'url="https://h/r?token={}"'),
        ('body: \\"password="hunter2"\\"', 'body: \\"password="{}"\\"'),
        ('url="password=\'hunter2" ok', "url=\"password='{}"),
    ],
)
def test_a_value_ends_at_its_own_quote(text: str, clean: str) -> None:
    clean = clean.replace("{}", FILTERED)
    assert Scrubber().scrub_text(text) == clean
    assert Scrubber().scrub_text(clean) == clean


def test_a_value_with_no_end_goes_to_the_end_of_the_text() -> None:
    out = Scrubber().scrub_text(r'"{\"password\":\"hun"ter2 and more')
    assert out == rf'"{{\"password\":\"{FILTERED}'
    assert "hunter2" not in Scrubber().scrub_deep('{"password=hunter2pw": 1}')


@pytest.mark.parametrize("text", [r"login password=\"hunter2", r"a='x' token=\'\' hunter2"])
def test_a_query_with_an_escaped_secret(text: str) -> None:
    scrubber = Scrubber()
    assert scrubber.scrub_query_string(f"log={text}&b=1") == f"log={FILTERED}&b=1"
    assert scrubber.scrub_body(f"log={text}&b=1", True) == f"log={FILTERED}&b=1"
    assert scrubber.scrub_url(f"https://h/?log={text}") == f"https://h/?log={FILTERED}"


@pytest.mark.parametrize(
    ("text", "size"),
    [
        (
            r'"password"=\\\"https://h/r?a=&b=https://h/r?pin='
            r"'hunter2&password=x\\\", token:  "
            r'"a"=1',
            98,
        ),
        # The rule for the value of a usual key filters a quote that the plain rules need.
        (r"\'api_key\': \''secret':'hunter2 hunter2\\\"\\\"\ ", 45),
    ],
)
def test_a_cut_text_with_a_missing_quote(text: str, size: int) -> None:
    cut_text = cut(text + " x" * 600, size)
    assert "hunter2" not in Scrubber().scrub_body(cut_text)
    assert "hunter2" not in Scrubber().scrub_text(cut_text)


# The secret parameter of a webhook

WORKFLOW = (
    "https://a.b.environment.api.powerplatform.com:443"
    "/workflows/1/triggers/manual/paths/invoke?sv=1.0"
)
CHAT = "https://chat.googleapis.com/v1/spaces/AAAA/messages"
CHAT_JSON = '{"u":"https:\\/\\/chat.googleapis.com\\/v1\\/spaces\\/A\\/messages?'


# The first four are cases of tests/fixtures/scrub/filter-cases.json of the server, and the
# others are cases of its unit tests.
@pytest.mark.parametrize(
    ("text", "expected"),
    [
        (
            f"POST {WORKFLOW}&sig=aB-c_1 (404), stop",
            f"POST {WORKFLOW}&sig={FILTERED} (404), stop",
        ),
        (
            f"POST {CHAT}?key=K1&token=T-1%3D (404), stop",
            f"POST {CHAT}?key={FILTERED}&token={FILTERED} (404), stop",
        ),
        (
            f'{{"url":"{WORKFLOW}\\u0026sig=aB-c_1","n":1}}',
            f'{{"url":"{WORKFLOW}\\u0026sig={FILTERED}","n":1}}',
        ),
        (
            "u=https%3A%2F%2Fchat.googleapis.com%2Fv1%3Fkey%3DK1%26token%3DT-1%253D&b=1",
            f"u=https%3A%2F%2Fchat.googleapis.com%2Fv1%3Fkey%3D{FILTERED}%26token%3D{FILTERED}&b=1",
        ),
        (
            "https://prod-1.westus.logic.azure.com/x?sv=1.0\\u0026sig=aB-c_1",
            f"https://prod-1.westus.logic.azure.com/x?sv=1.0\\u0026sig={FILTERED}",
        ),
        (
            CHAT_JSON + 'key\\u003dK1\\u0026token\\u003dT1\\u003d","b":1}',
            CHAT_JSON + f'key\\u003d{FILTERED}\\u0026token\\u003d{FILTERED}","b":1}}',
        ),
        (
            "u=x.logic.azure.us%252Fw%253Fsv%253D1%2526sig%253DaB%25252Bc%2526b%253D1",
            f"u=x.logic.azure.us%252Fw%253Fsv%253D1%2526sig%253D{FILTERED}%2526b%253D1",
        ),
        (f"{CHAT} is down. See https://a.test/?sort=key", None),
        ("https://a.test/?a=1 and logic.azure.com.a.test", None),
    ],
)
def test_the_secret_parameter_of_a_webhook(text: str, expected: str | None) -> None:
    for scrubber in (Scrubber(), Scrubber().for_user()):
        assert scrubber.scrub_text(text) == (expected or text)
        assert scrubber.scrub_text(expected or text) == (expected or text)


def test_the_secret_of_a_webhook_never_stays_in_any_form() -> None:
    # The parts keep a check for secrets in the source from a false alarm.
    sig = "AbC-dEf" + "_123ghiJKL456mnoPQR789stuVWX0yzABC"
    token = "tOkEnAbC" + "dEf_123-ghiJKL456mnoPQR789stu"
    query = "api-version=1&sp=%2Ftriggers%2Fmanual%2Frun&sv=1.0"
    scrubber = Scrubber()
    for url in (
        f"{WORKFLOW}&{query}&sig={sig}",
        f"https://prod-12.westus.logic.azure.com:443/workflows/1/invoke?{query}&sig={sig}",
        f"{CHAT}?key={sig}&token={token}%3D",
    ):
        for form in (
            url,
            url.replace("&", "\\u0026"),
            url.replace("&", "&amp;"),
            url.replace("/", "\\/"),
            quote(url, safe=""),
            quote(quote(url, safe=""), safe=""),
        ):
            results = [
                scrubber.scrub_url(form),
                scrubber.scrub_body(f"text={form}"),
                scrubber.scrub_deep({"hook": form}),
            ]
            for text in (
                f"POST {form} failed (400), stop",
                f'{{"url":"{form}"}}',
                f'Get "{form}": dial tcp',
                f"https://proxy.test/?u={form}",
            ):
                results += [
                    scrubber.scrub_text(text),
                    scrubber.scrub_url(text),
                    scrubber.scrub_deep(text),
                    scrubber.scrub_text(cut(text + " more" * 1000, 300)),
                ]
            assert sig not in str(results), form
            assert token not in str(results), form


@pytest.mark.parametrize("start", ["", "chat.googleapis.com?key="])
def test_the_time_of_the_rule_for_webhooks_is_linear(start: str) -> None:
    scrubber = Scrubber()

    def cost(run: str, size: int) -> float:
        text = start + run * (size // len(run))
        began = time.process_time()
        scrubber.scrub_text(text)
        return time.process_time() - began

    for run in (
        "chat.googleapis.com",
        ".logic.azure.com?sig=",
        "chat.googleapis.com ",
        "&key=",
        "&key=%25",
        "%25",
        "%2525",
        "&key=a",
        "\\u003d",
        "\\/",
        ".api.",
        ".api.gov.powerplatform.",
    ):
        assert any(cost(run, 64_000) < 10 * cost(run, 16_000) + 0.05 for _ in range(5)), run

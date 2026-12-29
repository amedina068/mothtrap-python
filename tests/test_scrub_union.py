"""The rules of the SDK are the rules of the server and the rules of version 0.5.0 together.

Each secret here goes through a client.
"""

from __future__ import annotations

import json
from typing import Any
from urllib.parse import quote

import jsonschema
import pytest

import mothtrap
from mothtrap._scrub import rules
from mothtrap._scrub.source import Budget
from mothtrap.scrubber import FILTERED, Scrubber
from mothtrap.serializer import TRUNCATED

from .conftest import events, schema

SECRET = "Zq7Rk2Lm9Xp4Vt8Bn3Hs6Wd1Fg5Jc0"
GITHUB = f"ghp_{SECRET}a1B2c3"
FORM = {"Content-Type": "application/x-www-form-urlencoded"}
PEM = f"-----BEGIN PRIVATE KEY-----\nMIIEvQIBADANBgkqhkiG9w0B{SECRET}==\n-----END PRIVATE KEY-----"


def send(memory: mothtrap.MemoryTransport, event: dict[str, Any]) -> dict[str, Any]:
    memory.clear()
    mothtrap.init(transport=memory, register_error_handlers=False, request_body="always")
    assert mothtrap.capture_event({"message": {"formatted": "The payment failed"}, **event})
    [out] = events(memory)
    return out


def body(value: Any, headers: dict[str, str] | None = None) -> dict[str, Any]:
    return {"request": {"body": value, "headers": headers or {}}}


def line(text: str) -> dict[str, Any]:
    frame = {"file": "a.py", "line": 1, "in_app": True, "context": {"line": text}}
    return {"exceptions": [{"type": "E", "frames": [frame]}]}


def cut_keys() -> dict[str, dict[str, Any]]:
    """Private keys with header lines before the body, and with no end line or with a cut."""
    found: dict[str, dict[str, Any]] = {}
    for name, lines in (
        ("Proc-Type", "Proc-Type: 4,ENCRYPTED\nDEK-Info: AES-128-CBC,0123456789ABCDEF\n\n"),
        ("Version", "Version: 1\nComment: a-b c\n\n"),
        ("another name", "X-Made-By: a tool\n\n"),
    ):
        row = f"MIIEowIBAAKCAQEA{SECRET}"
        key = f"-----BEGIN RSA PRIVATE KEY-----\n{lines}{row}"
        long = ". " * 380 + key + f"\n{row}" * 200 + "\n-----END RSA PRIVATE KEY-----"
        found[f"a private key with {name} and no end"] = {"extra": {"a": key}}
        found[f"a private key with {name} and no end, in JSON"] = {
            "extra": {"a": json.dumps({"a": json.dumps(key)})}
        }
        found[f"a private key with {name} and a cut"] = {"extra": {"a": long}}
    return found


SECRETS: dict[str, dict[str, Any]] = {
    **cut_keys(),
    'a form body with a token and no "="': body(f"a=1&{GITHUB}&b=2", FORM),
    "a form body with a token as the key": body(f"{GITHUB}=1&b=2", FORM),
    "a form body that is JSON text": body(json.dumps({"password": SECRET}), FORM),
    "JSON text that the framework read as a key": body(
        {json.dumps({"password": SECRET}): ""}, FORM
    ),
    "a query with a token as the key": {"request": {"query": {GITHUB: ""}}},
    "an encoded token in a query": {"request": {"query": {"q": quote(f"Bearer {SECRET}")}}},
    "a private key in a form body": body(PEM, FORM),
    "a login after a private key": body("a=" + quote(f"{PEM}\npostgres://a:{SECRET}@host/x"), FORM),
    "a body that starts as a URL with a login": body(
        f"postgres://admin:{SECRET}@host/a?sslmode=on"
    ),
    'a body that is a URL, with "?" in the password': body(
        f"postgres://admin:a?{SECRET}@host/a?b=1"
    ),
    "a body that is a URL with a code": body(f"https://a.test/callback?code={SECRET}"),
    "a URL with a login in the path of a URL": {
        "request": {"url": "https://a.test/fetch/" + quote(f"https://user:{SECRET}@host/x", "")}
    },
    "a token in the place of the user": {
        "extra": {"remote": f"https://{SECRET}:x-oauth-basic@github.com/acme/repo"}
    },
    "a token before a host with a path": {"extra": {"remote": f"{SECRET}@github.com/acme/repo"}},
    "a login before a host with a port": {"extra": {"proxy": f"admin:{SECRET}@proxy:8080"}},
    "a login after //": {"extra": {"proxy": f"//admin:{SECRET}@proxy"}},
    "a list of headers": {"extra": {"dump": f"map[Authorization:[{SECRET}] Accept:[a/b]]"}},
    "a context with the name of a secret": {"contexts": {"password": {"value": SECRET}}},
    'a random text in "key"': {"extra": {"key": SECRET}},
    'a random text in "code"': {"extra": {"oauth_result": {"code": SECRET}}},
    "a source line with a text": line(f"signature = '{SECRET}'"),
    "a source line of a script": line(f"curl -d token={SECRET} https://a.test"),
    "a source line with an option": line(f"mysql --password {SECRET}"),
    "a source line with an option in quotes": line(f'mysql --password "{SECRET}"'),
    "a source line with an option in a text": line(f"run(\"--password '{SECRET}'\")"),
    'a random text in an object with the name "key"': {"extra": {"key": {"v": SECRET}}},
    'a random text in an object with the name "key", in JSON': {
        "extra": {"a": json.dumps({"key": {"v": SECRET}})}
    },
    "a login in the user": {"user": {"id": 1, "proxy": f"admin:{SECRET}@proxy:8080"}},
    "an address in a secret of a URL": {
        "request": {"headers": {"Referer": f"https://a.test/?token=ana@b.test's {SECRET}&a=1"}}
    },
    "a text after an escaped secret with no end": {
        "extra": {"raw": rf'got "{{\"password\":\"a1" b" {SECRET}'}
    },
    "JSON text with no end": {"extra": {"raw": f'{{"password":"{SECRET}'}},
    "a quote in the secret": {"extra": {"raw": rf'"{{\"password\":\"hun"{SECRET}\"}}"'}},
}


@pytest.mark.parametrize("name", SECRETS)
def test_a_secret_stays_in_the_app(memory: mothtrap.MemoryTransport, name: str) -> None:
    text = json.dumps(send(memory, SECRETS[name]))
    assert SECRET not in text
    assert FILTERED in text


def test_an_auth_object_and_a_session_object_keep_their_fields(
    memory: mothtrap.MemoryTransport,
) -> None:
    session = {"theme": "dark", "password": "a2"}
    event = send(
        memory,
        {
            "extra": {"auth": {"guard": "web", "token": "a1"}, "session": session},
            "contexts": {"session": {"theme": "dark"}},
        },
    )
    assert event["extra"] == {
        "auth": {"guard": "web", "token": FILTERED},
        "session": {"theme": "dark", "password": FILTERED},
    }
    assert event["contexts"]["session"] == {"theme": "dark"}


@pytest.mark.parametrize("part", ["[", '{"a":', '[{"password":', '"', '\\"'])
def test_a_deep_body_does_not_lose_the_event(memory: mothtrap.MemoryTransport, part: str) -> None:
    text = part * (4096 // len(part))
    message = {"message": {"formatted": text}}
    for fields in (body(text), body(text, FORM), {"extra": {"raw": text}}, message):
        assert send(memory, fields)["message"]


@pytest.mark.parametrize("error", [RecursionError, ValueError, MemoryError])
def test_a_rule_that_fails_filters_the_text_and_keeps_the_event(
    memory: mothtrap.MemoryTransport, monkeypatch: pytest.MonkeyPatch, error: type[Exception]
) -> None:
    def fail(*_args: Any) -> str:
        raise error

    monkeypatch.setattr(rules, "filter_text", fail)
    event = send(memory, {"extra": {"a": f"password={SECRET}"}, **body(f"a={SECRET} x", FORM)})
    assert event["message"]["formatted"] == FILTERED
    assert event["extra"] == {"a": FILTERED}
    assert SECRET not in json.dumps(event)


KEY_LINES = [
    "-----BEGIN RSA PRIVATE KEY-----",
    "proc-type: 4,encrypted",
    "",
    f"MIIEowIBAAKCAQEA{SECRET}",
    f"x{SECRET}",
]


@pytest.mark.parametrize(
    "text",
    [
        "\n".join(f"2026-12-28 10:00:00 INFO {line}" for line in KEY_LINES),
        "\n".join(f"> {line}" for line in KEY_LINES),
        " +\n".join(f"'{line}\\n'" for line in KEY_LINES),
        "[\n" + ",\n".join(f"  '{line}'" for line in KEY_LINES),
        "\n".join(KEY_LINES),
        " ".join(KEY_LINES),
        "-----BEGIN PRIVATE KEY-----\n" + SECRET[:9] + "...",
    ],
)
def test_a_private_key_with_other_text_between_its_lines(
    memory: mothtrap.MemoryTransport, text: str
) -> None:
    fields = {"message": {"formatted": text}, "extra": {"a": text}, **body(text)}
    out = json.dumps(send(memory, fields))
    assert SECRET[:9] not in out
    assert "MIIE" not in out


@pytest.mark.parametrize(
    "text",
    [
        "The file must start with -----BEGIN PRIVATE KEY-----. Look at /etc/ssl/private/Key01.pem",
        "No -----BEGIN PRIVATE KEY----- line: the file is empty",
        "InvalidArgumentException: -----BEGIN PRIVATE KEY----- in OpenSslKeyReaderException",
    ],
)
def test_a_text_about_the_start_line_of_a_private_key_stays(
    memory: mothtrap.MemoryTransport, text: str
) -> None:
    assert send(memory, {"extra": {"a": text}})["extra"] == {"a": text}


def test_a_name_with_a_path_or_an_option_has_its_value_filtered() -> None:
    names = ("/prod/db/password: ", "config/passphrase: ", "@refreshToken: ", "/db/password:")
    for name in (*names, "--password=>", "--clave ", "--user[clave] "):
        assert Scrubber().scrub_text(f"No {name}{SECRET} here") == f"No {name}{FILTERED} here"
    for text in ("GET http://my-secret:8200/v1", "http://a-token:80", "/password: Required"):
        assert Scrubber().scrub_text(text) == text


def test_a_clear_secret_in_a_list_does_not_stop_the_other_rules() -> None:
    value = {"session_type": ["Bearer abc.def-123456", 1, {"a": "4111111111111111", "pin": 7}]}
    assert Scrubber().scrub_deep(value) == {
        "session_type": [f"Bearer {FILTERED}", 1, {"a": FILTERED, "pin": FILTERED}]
    }


LINE = "a line of text\n"


@pytest.mark.parametrize(
    "start", ["bob {}\n", "<a>bob {}</a>\n", "[bob, {}]\n", "{{bob: {}}}\n", '{{"a": "{}"\n']
)
@pytest.mark.parametrize("count", [10, 100, 1000])
def test_a_word_in_any_part_of_a_text_body_filters_the_body(
    memory: mothtrap.MemoryTransport, start: str, count: int
) -> None:
    text = start.format("x1") + LINE * count
    out = send(memory, body(text + "the password is above"))
    assert out["request"]["body"] == FILTERED
    out = send(memory, body(text))
    assert out["request"]["body"][:20] == text[:20]


def test_a_form_that_is_cut_keeps_its_first_fields(memory: mothtrap.MemoryTransport) -> None:
    text = "&".join(f"a{index}=text" for index in range(500)) + "&password=x"
    out = send(memory, body(text, FORM))
    assert out["request"]["body"].startswith("a0=text&a1=text")


HOSTILE = [f"--password {SECRET} @:" * 200] * 100
LONG = "The user opened the cart. " * 200


def test_an_event_has_one_limit_for_its_texts(memory: mothtrap.MemoryTransport) -> None:
    extra = {"a": HOSTILE, "b": {"c": HOSTILE}}
    event = send(memory, {"extra": extra, "tags": {"release": "one"}})
    assert event["message"]["formatted"] == "The payment failed"
    assert event["tags"] == {"release": "one"}
    assert TRUNCATED in json.dumps(event["extra"])
    assert SECRET not in json.dumps(event)

    # Long texts leave some space for the short texts after them.
    event = send(memory, {"extra": {"a": [LONG] * 100, "b": [LONG] * 100, "plan": "pro"}})
    assert event["extra"]["b"][99] == TRUNCATED
    assert event["extra"]["plan"] == "pro"

    # A number has no text to read, so it stays after the limit. The rules for its key apply.
    own = {"own": 1, "rate": 0.5, "pin": 4821}
    event = send(memory, {"extra": extra, "contexts": {"app": {"rows": HOSTILE, **own}}})
    del event["contexts"]["app"]["rows"]
    assert event["contexts"]["app"] == {"own": 1, "rate": 0.5, "pin": FILTERED}

    # The next event has its own limit.
    assert send(memory, {"extra": {"a": "text"}})["extra"] == {"a": "text"}


def test_an_event_over_the_limit_keeps_its_form(
    memory: mothtrap.MemoryTransport,
) -> None:
    data = {"row": {"id": "a", "tags": ["b"]}, "name": "c", "rows": HOSTILE}
    crumb = {"timestamp": "2026-12-28T10:00:00.000000Z", "message": "open", "data": data}
    frame = {"file": "a.py", "line": 1, "in_app": True, "vars": data}
    event = send(
        memory,
        {
            "timestamp": "2026-12-28T10:00:00.000000Z",
            "level": "error",
            "platform": "python",
            "message": {"formatted": "The payment failed", "params": [HOSTILE, {"a": "b"}, ["c"]]},
            "exceptions": [
                {"type": "E", "frames": [frame] * 3, "mechanism": {"type": "a", "data": data}}
            ],
            "contexts": {f"context{index}": data for index in range(5)},
            "breadcrumbs": [crumb] * 5,
            "user": {"id": "7", "data": data},
            "tags": {"region": "mx"},
            "extra": {f"value{index}": data for index in range(5)},
        },
    )
    assert json.dumps(event).count(TRUNCATED) > 50
    assert set(event["message"]) == {"formatted", "params"}
    for value in (
        *(event["contexts"][f"context{index}"] for index in range(5)),
        *(item["data"] for item in event["breadcrumbs"]),
        *(item["vars"] for item in event["exceptions"][0]["frames"]),
        event["exceptions"][0]["mechanism"]["data"],
        event["user"]["data"],
    ):
        assert value.keys() == data.keys()
    assert event["extra"].keys() == {f"value{index}" for index in range(5)}
    item = {"type": "event", "id": "01234567-89ab-4cde-8f01-23456789abcd", "data": event}
    sdk = {"name": "mothtrap.python", "version": "1"}
    batch = {"sent_at": "2026-12-28T10:00:00.000000Z", "sdk": sdk, "items": [item]}
    rules = schema()
    if rules is not None:
        jsonschema.validate(batch, rules)


def test_a_large_value_does_not_remove_the_small_ones(memory: mothtrap.MemoryTransport) -> None:
    rows = [{f"line{index}": "item name " * 30 for index in range(20)} for _ in range(100)]
    small = {"order_id": 42, "customer": {"id": "c-17", "plan": "pro"}}
    order = {"id": 42, "state": "paid"}
    time = "2026-12-28T10:00:00.000000Z"
    crumbs = [{"timestamp": time, "message": "open", "data": {"page": "/cart"}}] * 5
    event = send(
        memory,
        {"extra": {"rows": rows, **small}, "contexts": {"order": order}, "breadcrumbs": crumbs},
    )
    assert TRUNCATED in json.dumps(event["extra"]["rows"])
    assert list(event["extra"]) == ["rows", *small]
    assert event["extra"].items() >= small.items()
    assert event["contexts"]["order"] == order
    assert event["breadcrumbs"] == crumbs

    # The local variables of a frame do not remove the small values.
    frame = {"file": "a.py", "line": 1, "in_app": True}
    frames = [{**frame, "vars": {"rows": rows}}, {**frame, "vars": {"id": "a-1"}}]
    event = send(
        memory,
        {"exceptions": [{"type": "E", "frames": frames}], "extra": small, "breadcrumbs": crumbs},
    )
    found = event["exceptions"][0]["frames"]
    assert TRUNCATED in json.dumps(found[0]["vars"])
    assert found[1]["vars"] == {"id": "a-1"}
    assert event["extra"] == small
    assert event["breadcrumbs"] == crumbs

    # The same applies to the fields of one context.
    fields = {"rows": rows, "state": "paid", "customer": {"id": "c-17"}}
    for place in ("contexts", "extra"):
        value = send(memory, {place: {"app": fields}})[place]["app"]
        assert list(value) == list(fields)
        assert TRUNCATED in json.dumps(value["rows"])
        assert (value["state"], value["customer"]) == ("paid", {"id": "c-17"})

    # A large context does not remove the small values of "extra".
    event = send(memory, {"extra": small, "contexts": {"cart": {"rows": rows}, "order": order}})
    assert TRUNCATED in json.dumps(event["contexts"]["cart"])
    assert event["extra"] == small
    assert event["contexts"]["order"] == order


def test_a_tuple_in_an_event_has_its_secrets_filtered(memory: mothtrap.MemoryTransport) -> None:
    frame = {"file": "a.py", "line": 1, "in_app": True, "vars": {"token": SECRET}}
    event = send(
        memory,
        {
            "exceptions": ({"type": "E", "message": f"token={SECRET}", "frames": (frame,)},),
            "stacktrace": {"frames": (frame,)},
            "breadcrumbs": ({"message": f"token={SECRET}"},),
        },
    )
    assert SECRET not in json.dumps(event)
    assert event["exceptions"][0]["frames"][0]["vars"] == {"token": FILTERED}


@pytest.mark.parametrize("size", [195, 250, 1100, 3000])
def test_the_end_of_a_long_key_tells_about_a_secret(
    memory: mothtrap.MemoryTransport, size: int
) -> None:
    key = "a" * size + "_password"
    data = {key: SECRET, "row": {key: [SECRET]}, "plan": "pro"}
    event = send(
        memory,
        {
            "extra": data,
            "contexts": {"app": data},
            "request": {"url": "https://a.test/", "body": data},
        },
    )
    assert SECRET not in json.dumps(event)
    for value in (event["extra"], event["contexts"]["app"], event["request"]["body"]):
        assert list(value) == [key[:197] + "...", "row", "plan"]
        assert value["plan"] == "pro"
    # A long key with no word for a secret keeps its value.
    event = send(memory, {"extra": {"a" * 300: "blue"}})
    assert event["extra"] == {"a" * 197 + "...": "blue"}


# The key rules find a random value under "code" and "key", and in the object of a session.
WORD = "zq9XkT2mVbR7pLs4Wd8N"
RANDOM = [
    WORD,
    *("4/0AX4XfWhzq9XkT2mVbR7", f"1//0g{WORD}", f"M.C507_BAY.2.U.-{WORD}"),
    *(f"0.AXoA{WORD}.AgABAAEAAAD", f"12|{WORD}", f"123456789:AA{WORD}"),
    *("base64:zq9X/kT2mVb+R7pLs4Wd8Nq1Zx3CzQ7Wm2Tk9Rb4Vx8=", "zq9X/kT2mVb+R7pLs4Wd8Nq1Zx3C"),
    "qL9+/x7Zk3P/a8Vd1Tm2Yw==",
]
USUAL = [
    *("E1234", "23000", "hunter2", "users.email_unique", "products:123:price", "1.14.0-beta.2"),
    *("uploads/aB3dE5fG7hJ9kL2mN4.jpg", r"App\Http\Controllers\OrderV2Controller", "es_MX"),
    *("7c9e6679-7425-40de-944b-e07fc1f90ae7", "orders:7c9e6679-7425-40de-944b-e07fc1f90ae7"),
    *("2026-12-28T10:00:00Z", "2026-12-28T10:00:00.123456+00:00", "invoices/2026/Q4/final.pdf"),
]


@pytest.mark.parametrize("value", RANDOM + USUAL)
def test_a_random_value_is_a_secret_under_some_names(value: str) -> None:
    clean = value if value in USUAL else FILTERED
    scrubber = Scrubber()
    for key in ("code", "key"):
        assert scrubber.scrub_text(f"failed {key}={value} now") == f"failed {key}={clean} now"
        assert scrubber.scrub_text(f"failed {key}='{value}' now") == f"failed {key}='{clean}' now"
        assert scrubber.scrub_tags({key: value}) == {key: clean}
    for data, expected in (
        ({"code": value, "a": [{"key": value}]}, {"code": clean, "a": [{"key": clean}]}),
        ({"auth": {"header": value}}, {"auth": {"header": clean}}),
        ({"session": {"login_web_59ba36": value}}, {"session": {"login_web_59ba36": clean}}),
        ({"session": {"a": {"b": value}}}, {"session": {"a": {"b": clean}}}),
    ):
        assert scrubber.scrub_deep(data) == expected
        assert scrubber.scrub_input(data).get("auth") == expected.get("auth")
        assert scrubber.scrub_contexts(data) == expected
        text = json.dumps(data)
        assert json.loads(scrubber.scrub_text(text)) == expected
        assert json.loads(scrubber.scrub_text(text.replace("/", "\\/"))) == expected
    items = scrubber.scrub_deep({"session": {"a": [value]}})
    assert items == {"session": {"a": [value] if value in USUAL else FILTERED}}


def test_a_json_text_with_no_escapes_in_a_value_has_its_keys_filtered() -> None:
    scrubber = Scrubber()
    for start in ("", "sent "):
        text = start + r"{\"password\":\"{\"user\":\"x\",\"token\": \"hunter2"
        assert "hunter2" not in scrubber.scrub_text(text)
        text = start + r"{\"password\":\"{\"password\":\"hunter2"
        clean = start + r"{\"password\":\"[Filtered]\"password\":\"[Filtered]"
        assert scrubber.scrub_text(text) == clean


@pytest.mark.parametrize("value", RANDOM + USUAL)
def test_escaped_json_has_the_same_rule_for_a_random_value(value: str) -> None:
    scrubber = Scrubber()
    for key in ("key", "code"):
        for slash in ("/", r"\/"):
            text = json.dumps({"id": 7, key: value}).replace("/", slash)
            clean = text if value in USUAL else json.dumps({"id": 7, key: FILTERED})
            # The text is in one JSON string, and then in two.
            for _ in range(2):
                text = json.dumps(text)[1:-1].replace("/", slash)
                clean = json.dumps(clean)[1:-1].replace("/", slash)
                assert scrubber.scrub_text(text) == clean
                assert scrubber.scrub_text(f"sent {text} now") == f"sent {clean} now"


@pytest.mark.parametrize("size", [195, 250, 1190, 1240, 3000])
def test_the_end_of_a_long_name_tells_about_a_secret(
    memory: mothtrap.MemoryTransport, size: int
) -> None:
    text = "a" * size + "_password"
    for key in (text, text.encode()):
        fields = {key: SECRET, "plan": "pro"}
        event = send(
            memory,
            {
                "extra": fields,
                "contexts": {text: {"a": SECRET}},
                "request": {"url": "https://a.test/", "body": fields, "headers": {text: SECRET}},
            },
        )
        assert SECRET not in json.dumps(event)
        assert event["extra"]["plan"] == "pro"
        assert event["request"]["body"]["plan"] == "pro"
    # A long name with no word for a secret keeps its value.
    headers = {"a" * 300: "blue", b"b" * 300: "blue"}
    event = send(memory, {"request": {"url": "https://a.test/", "headers": headers}})
    assert list(event["request"]["headers"].values()) == ["blue", "blue"]


def test_the_usual_fields_of_a_session_stay() -> None:
    session = {
        "user": "x",
        "last_page": "/cart/12",
        "started_at": "2026-12-28T10:00:00Z",
        "payment_intent_id": "pi_3MtwBwLkdIwHu7ix28a3tqPa",
        "orderId": WORD,
        "id": None,
        "cart": [{"payment_intent_id": "pi_3MtwBwLkdIwHu7ix28a3tqPa", "count": 1}],
    }
    data = {"session": session, "auth": {"guard": "web", "id": 7}}
    scrubber = Scrubber()
    assert scrubber.scrub_deep(data) == data
    assert scrubber.scrub_contexts(data) == data
    assert json.loads(scrubber.scrub_text(json.dumps(data))) == data
    ids = {"session_id": WORD, "id": WORD, "sid": WORD}
    assert scrubber.scrub_deep({"session": ids}) == {"session": dict.fromkeys(ids, FILTERED)}
    allowed = {"session": {"public_mark": WORD}}
    assert Scrubber(allow=["public_mark"]).scrub_deep(allowed) == allowed


def test_the_time_is_a_second_limit(
    memory: mothtrap.MemoryTransport, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(Budget, "SECONDS", 0.0)
    event = send(memory, {"extra": {"a": [LONG] * 100}})
    assert event["message"]["formatted"] == "The payment failed"
    assert event["extra"]["a"][99] == TRUNCATED


@pytest.mark.parametrize(
    "request_data",
    [{}, {"body": "password=" * 7000}, {"query": "a=b&" * 10_000}],
    ids=["headers", "body", "query"],
)
def test_the_data_of_the_request_does_not_use_the_limit_of_the_app(
    memory: mothtrap.MemoryTransport, request_data: dict[str, Any]
) -> None:
    marks = "@" * 14_000
    app: dict[str, Any] = {
        "extra": {"plan": "pro", "rows": ["The user opened the cart. " * 30] * 50},
        "contexts": {"cart": {"items": 3, "note": "gift"}},
        "tags": {"region": "mx"},
    }
    headers = {"User-Agent": marks, "Referer": marks, "X-A": marks}
    request = {"url": "https://a.test/x", "headers": headers, **request_data}
    event = send(memory, {**app, "request": request})
    assert event["message"]["formatted"] == "The payment failed"
    assert event["extra"] == app["extra"]
    assert event["tags"] == app["tags"]
    assert event["contexts"]["cart"] == app["contexts"]["cart"]


def test_the_headers_and_the_body_have_their_own_limits(memory: mothtrap.MemoryTransport) -> None:
    long = {"User-Agent": "@:" * 7000, "Referer": "@:" * 7000}
    rows = {f"k{index}": "@:" * 512 for index in range(100)}
    event = send(memory, {"request": {"headers": long, "body": {"plan": "pro"}}})
    assert event["request"]["body"] == {"plan": "pro"}
    event = send(
        memory, {"request": {"url": "https://a.test/x", "headers": {"Accept": "a/b"}, "body": rows}}
    )
    assert event["request"]["headers"] == {"Accept": "a/b"}
    assert event["request"]["url"] == "https://a.test/x"
    assert TRUNCATED in event["request"]["body"].values()


def test_the_data_of_the_app_does_not_use_the_limit_of_the_request(
    memory: mothtrap.MemoryTransport,
) -> None:
    request = {"url": f"https://a.test/x?token={SECRET}"}
    event = send(memory, {"extra": {"a": HOSTILE}, "request": request})
    assert event["request"]["url"] == f"https://a.test/x?token={FILTERED}"


def test_an_address_stays_only_in_the_user_and_in_the_fields_of_a_body(
    memory: mothtrap.MemoryTransport,
) -> None:
    address = "ana@example.com"
    event = send(
        memory,
        {
            "user": {"id": address, "email": address, "contact": f"Ana <{address}>"},
            "extra": {"a": f"mail to {address}", "imei": "490154203237518"},
            "tags": {"to": address},
            "contexts": {"mail": {"to": [address]}},
            "breadcrumbs": [{"message": f"to {address}", "data": {"to": address}}],
            "exceptions": [{"type": "E", "message": f"No user {address}"}],
            "request": {
                "url": f"https://a.test/?to={address}",
                "query": {"to": address, address: "x"},
                "body": {"to": address},
                "headers": {"X-To": address, "Referer": f"https://a.test/?to={address}"},
            },
        },
    )
    assert event["request"].pop("body") == {"to": address}
    assert event["request"]["headers"].pop("X-To") == address
    user = event.pop("user")
    assert (user["id"], user["email"]) == (address, address)
    assert user["data"] == {"contact": f"Ana <{address}>"}
    assert address not in json.dumps(event)
    assert event["exceptions"][0]["message"] == f"No user {FILTERED}"
    assert event["extra"] == {"a": f"mail to {FILTERED}", "imei": FILTERED}


# The rules make this text shorter, so the cut moves to the text after it.
LONG_KEY = (
    "-----BEGIN PRIVATE KEY-----\n"
    + "QUJDREVGR0hJSktMTU5PUFFSU1RVVldYWVo0NTY3ODkw" * 15
    + "\n-----END PRIVATE KEY-----\n"
)


@pytest.mark.parametrize(
    "secret",
    [GITHUB, f"--password {SECRET}", f"postgres://a:{SECRET}@host/x", f'{{"password":"{SECRET}"}}'],
)
@pytest.mark.parametrize(
    ("head", "size"), [("", 1024), (LONG_KEY, 1024), (LONG_KEY, 1024 + len(LONG_KEY))]
)
def test_a_cut_does_not_send_a_part_of_a_secret(
    memory: mothtrap.MemoryTransport, secret: str, head: str, size: int
) -> None:
    for kept in range(8, len(secret), 6):
        text = f"{head}{'.' * max(0, size - len(head) - kept)} {secret} tail"
        event = send(memory, {"extra": {"a": text}, **body("a=" + quote(text), FORM)})
        assert SECRET[:8] not in json.dumps(event), kept

"""The scrubber of the SDK has the rules of the Mothtrap server.

The files filter-cases.json, short-words.json and usual_messages.txt are copies of the files in
tests/fixtures/scrub of the server.
"""

from __future__ import annotations

import json
import re
import time
from typing import Any

import pytest

import mothtrap
from mothtrap._scrub.text import filter_private_keys
from mothtrap.client import Client
from mothtrap.options import Options
from mothtrap.scrubber import FILTERED, Scrubber
from mothtrap.serializer import cut

from .conftest import ROOT, only_event

# Only a project of the server has the switch "Hide email addresses".
CASES = [
    case
    for case in json.loads((ROOT / "tests" / "filter-cases.json").read_text(encoding="utf-8"))
    if not case.get("hide_emails")
]

# The cases that have another result after an event goes through the client. The key is the name
# of the case.
DIFFERENCES = {
    "a secret name at each depth": (
        "The SDK keeps 5 levels of the extra data. The other levels become [Truncated]."
    ),
    "JSON text: a name that tells about a secret and holds none": (
        "The SDK cuts a text of the extra data at 1024 characters."
    ),
    "the number of a phone stays": (
        "Version 0.5.0 filtered each number with 13 to 19 digits and a correct check digit."
    ),
    "a text that is not JSON and not a form stays": (
        "The text has a sensitive word, and no rule knows its form. See Rules.body()."
    ),
    "a login in a text: encoded text": "Version 0.5.0 filtered the full encoded text.",
    "a login in a text: text that is encoded two times": (
        "Version 0.5.0 filtered the full encoded text."
    ),
    "a login in a text: a quote in encoded text": "Version 0.5.0 filtered the full encoded text.",
    "the value of a very long secret name is a secret": "The SDK cuts a key at 200 characters.",
}


def place(name: str, value: Any, route: str | None) -> tuple[dict[str, Any], list[str | int]]:
    """The fields of an event with the value, and the path of the value in it."""
    crumb = {"timestamp": "2026-12-24T10:39:59.000000Z", "level": "info", "type": "http"}
    frame = {"file": "a.py", "line": 1, "in_app": True, "vars": value}
    if name == "context":
        return {"contexts": {"app": value}}, ["contexts", "app"]
    if name == "breadcrumb":
        return {"breadcrumbs": [{**crumb, "data": value}]}, ["breadcrumbs", 0, "data"]
    if name == "breadcrumb.category":
        return {"breadcrumbs": [{**crumb, "category": value}]}, ["breadcrumbs", 0, "category"]
    if name == "frame_vars":
        path: list[str | int] = ["exceptions", 0, "frames", 0, "vars"]
        return {"exceptions": [{"type": "E", "frames": [frame]}]}, path
    if name == "exception.type":
        return {"exceptions": [{"type": value}]}, ["exceptions", 0, "type"]
    if name in ("request.query", "request.headers"):
        field = name.removeprefix("request.")
        return {"request": {field: value}}, ["request", field]
    if name == "request.data":
        return {"request": {"body": value}}, ["request", "body"]
    if name == "url":
        event: dict[str, Any] = {"request": {"url": value}}
        if route is not None:
            event["transaction"] = f"GET {route}"
        return event, ["request", "url"]
    if name == "message":
        return {"message": {"formatted": value}}, ["message", "formatted"]
    if name == "user.data":
        return {"user": {"id": "1", "data": value}}, ["user", "data"]
    assert name in ("extra", "tags", "transaction", "logger", "server_name"), name
    return {name: value}, [name]


def through_the_client(name: str, value: Any, route: str | None) -> Any:
    memory = mothtrap.MemoryTransport()
    client = Client(
        Options(url="https://errors.example.com", key="mts_" + "a" * 32, transport=memory)
    )
    event, path = place(name, value, route)
    client.capture_event({"message": {"formatted": "x"}, **event})
    client.flush()
    found: Any = json.loads(json.dumps(only_event(memory)))
    for key in path:
        found = found[key]
    return found


# The places where an email address stays: the user, a name that the app gives, a header, and the
# fields of a body.
EMAIL_PLACES = (
    *("user.data", "logger", "server_name", "exception.type", "breadcrumb.category"),
    *("request.data", "request.headers"),
)


def of_the_sdk(value: Any, place: str, is_text: bool = False) -> Any:
    """The result of the server after the two rules that only the SDK has.

    The server lets an email address stay, and also the name in the login of a URL. The SDK
    filters them, as version 0.5.0 did, because apps tell their users so.
    """
    if isinstance(value, dict):
        return {key: of_the_sdk(item, place) for key, item in value.items()}
    if isinstance(value, list):
        return [of_the_sdk(item, place) for item in value]
    if not isinstance(value, str):
        return value
    if place in EMAIL_PLACES[:5]:
        return value
    value = re.sub(r"[\w.%+\-]*:\[Filtered\]@(?=[a-z0-9])", f"{FILTERED}@", value)
    if place in EMAIL_PLACES and not is_text:
        return value
    address = r"(?<![\w.%+\-])[\w.%+\-]+(?:@|%40)[a-z0-9\-]+(?:\.[a-z0-9\-]+)*\.[a-z]{2,}"
    return re.sub(address, FILTERED, value, flags=re.IGNORECASE)


@pytest.mark.parametrize(
    "case", CASES, ids=[f"{index} {case['place']}" for index, case in enumerate(CASES)]
)
def test_a_case_has_the_result_of_the_server(case: dict[str, Any]) -> None:
    actual = through_the_client(case["place"], case["input"], case.get("route"))
    expected = of_the_sdk(case["expected"], case["place"], isinstance(case["input"], str))
    if case["name"] in DIFFERENCES and case["place"] != "tags":
        assert actual != expected, "The case has no difference now. Remove it."
        if case["name"].startswith("a login"):
            expected = f"u={FILTERED}"
        elif "imei" in expected:
            expected = dict.fromkeys(expected, FILTERED)
        elif case["place"] == "request.data":
            assert actual == FILTERED
            return
        # The rules alone, with no limit of the SDK.
        actual = Scrubber().scrub_deep(case["input"])
    assert actual == expected, case["name"]


def test_the_list_of_differences_has_only_cases_of_the_server() -> None:
    assert len(CASES) == 383
    assert DIFFERENCES.keys() <= {case["name"] for case in CASES}


def test_a_short_word_in_a_usual_word_is_not_a_secret() -> None:
    table = json.loads((ROOT / "tests" / "short-words.json").read_text(encoding="utf-8"))
    for group, expected in (("filtered", FILTERED), ("stays", "x")):
        assert table[group]
        out = Scrubber().scrub_deep(dict.fromkeys(table[group], "x"))
        assert out == dict.fromkeys(table[group], expected)


WEBHOOK = "https://prod-1.westus.logic.azure.com/x?sv=1.0"


@pytest.mark.parametrize(
    ("rule", "text", "expected"),
    [
        # A quote in a part of a command line, as the shell writes it.
        (
            "text",
            r"'mysqldump' '--password=it'\''s hunter2' 'shop'",
            "'mysqldump' '--password=[Filtered]' 'shop'",
        ),
        (
            "text",
            """mysqldump '--password=it'"'"'s hunter2' shop""",
            "mysqldump '--password=[Filtered]' shop",
        ),
        # A query with no "=".
        ("url", "https://a.test/?4111111111111111", "https://a.test/?[Filtered]"),
        # The URL of a webhook that comes from JSON text or from HTML.
        ("url", WEBHOOK + r"\u0026sig=aB-c_1", WEBHOOK + r"\u0026sig=[Filtered]"),
        ("body", f"text={WEBHOOK}&amp;sig=aB-c_1", f"text={WEBHOOK}&amp;sig=[Filtered]"),
        # A token after a letter that is not ASCII.
        ("text", "\u00e9" + "AKIA" + "IOSFODNN7EXAMPLE", "\u00e9[Filtered]"),
    ],
)
def test_the_sdk_filters_more_than_the_server(rule: str, text: str, expected: str) -> None:
    """In these places, the server lets a secret stay."""
    scrubber = Scrubber()
    rules = {"text": scrubber.scrub_text, "url": scrubber.scrub_url, "body": scrubber.scrub_body}
    assert rules[rule](text) == expected


def test_the_code_of_an_oauth_request_is_a_secret_in_a_context() -> None:
    # The server filters it at each depth, but not at the first level of a context.
    context = {"grant_type": "authorization_code", "code": "abc123"}
    assert Scrubber().scrub_contexts({"login": context}) == {
        "login": {"grant_type": "authorization_code", "code": FILTERED}
    }


# The server has no rule for source lines. In code, a name such as "token" is most times before
# an expression, so a value with no quotes is a secret only when it touches the "=".
CODE = [
    "token = request.headers.get('X-Token')",
    'password = os.environ["DB_PASSWORD"]',
    "def login(user, password=None, token: str = DEFAULT) -> None:",
    'name, _, value = token.partition("=")',
    'SESSION = {"token": token, "password": get_password("db")}',
    'url = f"https://a.test/?token={token}&password={self.password}"',
    'cursor.execute("UPDATE users SET password=%s", [password])',
    'parser.add_argument("--token", default=None)',
    'if password == other and token != "":',
    "session_store = 'redis'",
]


@pytest.mark.parametrize("line", CODE)
def test_a_source_line_keeps_its_code(line: str) -> None:
    assert Scrubber().scrub_line(line) == line


@pytest.mark.parametrize(
    ("line", "expected"),
    [
        ('password = "hunter2"', 'password = "[Filtered]"'),
        ("password = b'hunter2'", "password = b'[Filtered]'"),
        ('{"password": "hunter2", "user": "ana"}', '{"password": "[Filtered]", "user": "ana"}'),
        (
            'connect(host, password="hunter2", port=5)',
            'connect(host, password="[Filtered]", port=5)',
        ),
        ("curl -d token=hunter2 https://a.test", "curl -d token=[Filtered] https://a.test"),
        ("Client(secret=secret, user=user)", "Client(secret=[Filtered], user=user)"),
        ('connect("host=db password=hunter2")', 'connect("host=db password=[Filtered]")'),
        (
            'create_engine("postgres://app:hunter2@db/x")',
            'create_engine("postgres://[Filtered]@db/x")',
        ),
        ('x = "' + "ghp_" + "a1B2" * 9 + '"', 'x = "[Filtered]"'),
    ],
)
def test_a_source_line_with_a_secret(line: str, expected: str) -> None:
    assert Scrubber().scrub_line(line) == expected


@pytest.mark.parametrize("size", [64, 200, 1024])
def test_a_secret_at_the_cut_of_a_text_does_not_go_out(size: int) -> None:
    secret = "hunter2" * 300
    token = "eyJ" + "a1B2" * 900
    for text in (
        f'{{"id": 5, "password": "{secret}"}}',
        f"password='{secret}'",
        f"{'a ' * 20}--password {secret}",
        f"token {token}",
        "x" * (size - 20) + " 4111 1111 1111 1111",
        "x" * (size - 20) + " https://app:hunter2pw@db.test/a",
    ):
        scrubber = Scrubber()
        short = cut(text, size)
        for out in (scrubber.scrub_text(short), scrubber.scrub_deep({"a": short})["a"]):
            assert len(out) <= size
            for part in ("hunter2", "a1B2", "4111", "eyJ"):
                assert part not in out


PARTS = [
    *("password=", "password='a'b", r"password='a'\''b", "token: ", "(token)=(", '{"password":'),
    *("[", '{"a":"', r"\"", "--token ", "'--token=", "<password>", "4 ", "4111 ", "a:b@", "@"),
    *("https://a:b@", "%40", "code=1&", "&", "=", "https://hooks.slack.com/services/", "hook.a."),
    *("discord.com/api/webhooks/1/a ", "AKIA", "eyJ-", "eyJa.", "-----BEGIN PRIVATE KEY-----"),
    *("\u00e9", "cookie: a=b; ", "ana:", "x:a@b.cd,", "'token' => ", '"token": '),
]


@pytest.mark.parametrize("part", PARTS)
def test_the_rules_need_linear_time(part: str) -> None:
    scrubber = Scrubber()

    def seconds(size: int) -> float:
        text = part * (size // len(part)) + " make.com/x"
        start = time.process_time()
        scrubber.scrub_text(text)
        scrubber.scrub_body(text)
        scrubber.scrub_url("https://a.test/" + text)
        scrubber.scrub_deep({"a": text})
        scrubber._line.__wrapped__(text)
        return time.process_time() - start

    # The second text is 8 times longer. Two loops need 64 times the time. Other programs also
    # make a test slow, so one good result is enough.
    assert any(seconds(48_000) < 24 * seconds(6_000) + 0.01 for _ in range(8))


@pytest.mark.parametrize("start", ["", "comment:", "comment:x\n"])
@pytest.mark.parametrize(
    "part",
    [
        "a",
        "aA",
        "a\n",
        "a\\",
        "a" * 16 + ":",
        "/a",
        "\n",
        "+",
        "+a",
        "/+",
        "=",
        "\\",
        "\\n",
        ">",
        "' ",
    ],
)
def test_the_look_for_the_body_of_a_private_key_needs_linear_time(start: str, part: str) -> None:
    def seconds(size: int, end: str) -> float:
        text = f"-----BEGIN RSA PRIVATE KEY-----{start}{part * (size // len(part))}{end}"
        begin = time.process_time()
        filter_private_keys(text)
        return time.process_time() - begin

    for end in (":", "...x"):
        assert any(seconds(24_000, end) < 24 * seconds(3_000, end) + 0.01 for _ in range(8))


@pytest.mark.parametrize(
    ("start", "part", "end"),
    [
        ('{"code":', "-", ""),
        ("h://a:", "b/", "@x"),
        ("h://a:", "b?", "@x"),
        ("h%3a%2f%2fa:", "b%2f", "%40x"),
        ("m:/", "/:A", "@"),
        ("h://a@", "b:c#", "@x"),
        ("://a", ":", "a,#&@"),
    ],
)
def test_a_long_value_needs_linear_time(start: str, part: str, end: str) -> None:
    scrubber = Scrubber()

    def seconds(size: int) -> float:
        text = start + part * (size // len(part)) + end
        begin = time.process_time()
        scrubber.scrub_text(text)
        scrubber.scrub_body(text)
        return time.process_time() - begin

    assert any(seconds(24_000) < 24 * seconds(3_000) + 0.01 for _ in range(8))


def test_a_cause_with_many_letters_needs_little_time() -> None:
    start = time.process_time()
    Scrubber().scrub_deep({"query": {"code": "A_" * 31 + "!"}, "params": {"code": "A_" * 31 + "!"}})
    assert time.process_time() - start < 1

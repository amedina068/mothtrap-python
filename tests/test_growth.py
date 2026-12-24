"""Tests that a small text of a user cannot fill the memory of the app.

Each path runs in a new process with a limit for its memory and its time.
"""

from __future__ import annotations

import json
import subprocess
import sys
import textwrap
import time
from pathlib import Path

import pytest

from mothtrap.scrubber import FILTERED, Scrubber

HEAD = r"""
import json, logging, resource, sys, urllib.parse
import mothtrap
from mothtrap.integrations.wsgi import MothtrapWSGIMiddleware

def nest(levels, start="password=x"):
    text = start
    for _ in range(levels):
        text = '["' + text.replace("\\", "\\u005c").replace('"', "\\u0022") + '"]'
    return text

def many(count, form):
    return "{" + ",".join(form % number for number in range(count)) + "}"

# The SDK reads 2048 characters of a value, and 20 levels are shorter than that.
DATA = {
    "nested": nest(20),
    "more nested": nest(24),
    "nested with no secret": nest(20, "hello"),
    "nested dict": nest(19, '{"password":"x"}'),
    "nested list": nest(19, '["password=x","b"]'),
    "nested URL": nest(19, "https://h/?token=x"),
    "nested in a dict": json.dumps({"a": [nest(19)] * 3}),
    "deep": "[" * 20000 + "]" * 20000,
    "deep and open": '{"a":' * 5000,
    "many keys": many(4000, '"a%d":"password=x"'),
    "many numbers": "[" + ",".join(["1e15"] * 10000) + "]",
    "long key": "authors" * 5000 + "=x",
}

def wsgi(text, query="", content_type="application/json"):
    import io
    body = text.encode()

    def app(environ, start_response):
        raise ValueError("bad")

    environ = {
        "REQUEST_METHOD": "POST", "PATH_INFO": "/", "QUERY_STRING": query,
        "CONTENT_TYPE": content_type, "CONTENT_LENGTH": str(len(body)),
        "wsgi.input": io.BytesIO(body), "HTTP_REFERER": "https://h/?a=" + text[:3000],
    }
    try:
        MothtrapWSGIMiddleware(app)(environ, lambda *args: None)
    except ValueError:
        pass

memory = mothtrap.MemoryTransport()
mothtrap.init(
    transport=memory, request_body="always",
    logging_event_level=logging.ERROR, logging_breadcrumb_level=logging.INFO,
)
"""

PATHS = {
    "message": "mothtrap.capture_message(text)",
    "exception": """
        try: raise ValueError(text)
        except ValueError as error: mothtrap.capture_exception(error)
    """,
    "extra": "mothtrap.set_extra('payload', text); mothtrap.capture_message('m')",
    "context": "mothtrap.set_context('payload', {'a': text}); mothtrap.capture_message('m')",
    "tag": "mothtrap.set_tag('payload', text); mothtrap.capture_message('m')",
    "user": "mothtrap.set_user({'id': text, 'name': text}); mothtrap.capture_message('m')",
    "breadcrumb": """
        mothtrap.add_breadcrumb(message=text, data={"a": text})
        mothtrap.capture_message("m")
    """,
    "event": "mothtrap.capture_event({'message': 'm', 'extra': {'a': text}})",
    "json body": "wsgi(text)",
    "json string in a body": "wsgi(json.dumps({'a': text}))",
    "query": "wsgi('{}', 'a=' + urllib.parse.quote(text))",
    "form": "wsgi('a=' + urllib.parse.quote(text), '', 'application/x-www-form-urlencoded')",
    "body and query as text": """
        request = {"method": "POST", "url": "https://h/", "body": text, "query": "a=" + text}
        mothtrap.capture_event({"message": "m", "request": request})
    """,
    "local variable": """
        def fail(payload):
            raise ValueError("bad")
        try: fail(text)
        except ValueError as error: mothtrap.capture_exception(error)
    """,
    "logging arguments": "logging.getLogger('app').error('got %s', text)",
    "logging extra": "logging.getLogger('app').error('bad', extra={'payload': text})",
    "logging breadcrumb": """
        logging.getLogger("app").warning("got %s", text, extra={"payload": text})
        mothtrap.capture_message("m")
    """,
    "celery": """
        from celery import Celery
        from celery.app.trace import build_tracer
        mothtrap.init(transport=memory)
        app = Celery("tests", broker="memory://", set_as_current=False)
        app.conf.task_ignore_result = True

        @app.task(name="fail")
        def fail(payload):
            raise ValueError(payload)

        app.finalize()
        info = {"id": "t-1", "is_eager": False, "delivery_info": {}}
        build_tracer("fail", fail, app=app)("t-1", (text,), {}, info)
    """,
}

TAIL = """
import time
mothtrap.capture_message("The first event starts the thread and loads the modules.")
mothtrap.flush(20)
for name, text in DATA.items():
    before = len(memory.events)
    # The limit is for the memory that this text needs.
    size = int(open("/proc/self/statm").read().split()[0]) * resource.getpagesize()
    highest = resource.getrlimit(resource.RLIMIT_AS)[1]
    resource.setrlimit(resource.RLIMIT_AS, (size + (80 << 20), highest))
    start = time.process_time()
    path(text)
    assert mothtrap.flush(20)
    assert time.process_time() - start < 5, name
    sent = memory.events[before:]
    print(json.dumps([name, len(sent), len(json.dumps(sent, default=str))]))
"""


@pytest.mark.skipif(not Path("/proc/self/statm").exists(), reason="needs Linux")
@pytest.mark.parametrize("path", PATHS)
def test_a_text_cannot_fill_the_memory(path: str, tmp_path: Path) -> None:
    script = tmp_path / "app.py"
    body = textwrap.indent(textwrap.dedent(PATHS[path]).strip(), "    ")
    script.write_text(f"{HEAD}\ndef path(text):\n{body}\n{TAIL}")
    result = subprocess.run(
        [sys.executable, str(script)], capture_output=True, text=True, timeout=60
    )
    assert result.returncode == 0, result.stderr[-2000:]
    lines = [json.loads(line) for line in result.stdout.splitlines()]
    assert len(lines) == 12
    for name, count, size in lines:
        assert count == 1, (name, result.stderr[-2000:])
        assert size < 1_200_000, name


def nest(levels: int, start: str, plain: bool = True) -> str:
    text = start
    for _ in range(levels):
        if plain:
            text = json.dumps({"a": text})
        else:
            hidden = text.replace("\\", "\\u005c").replace('"', "\\u0022")
            text = f'{{"a":"{hidden}"}}'
    return text


@pytest.mark.parametrize("plain", [True, False])
def test_json_in_json_has_four_levels(plain: bool) -> None:
    scrubber = Scrubber()
    for levels in range(1, 9):
        text = nest(levels, "password=hunter2 ok", plain)
        for clean in (scrubber.scrub_deep(text), scrubber.scrub_body(text)):
            assert "hunter2" not in clean
            assert len(clean) < 2 * len(text) + 100
            value = clean
            for _ in range(min(levels, 4)):
                value = json.loads(value)["a"]
            assert value == (f"password={FILTERED} ok" if levels <= 4 else FILTERED)


@pytest.mark.parametrize(
    "start",
    [
        "hello",
        "password=x",
        '{"password":"x"}',
        '["password=x","token=y"]',
        "https://h/?token=x&a=1",
        '{"url":"https://h/?token=x"}',
        '"' * 40 + " password=x",
        "\\" * 40 + " password=x",
    ],
)
def test_no_rule_makes_a_nested_text_much_longer(start: str) -> None:
    scrubber = Scrubber()
    rules = (
        scrubber.scrub_text,
        scrubber.scrub_line,
        scrubber.scrub_deep,
        scrubber.scrub_body,
        scrubber.scrub_url,
        scrubber.scrub_query_string,
    )
    for levels in (1, 2, 3, 4, 5, 8, 16, 20):
        text = nest(levels, start, plain=False)
        for rule in rules:
            assert len(rule(text)) < 2 * len(text) + 20, (levels, rule)


def test_json_in_json_with_no_secret_stays() -> None:
    text = nest(4, '"quoted" text')
    assert Scrubber().scrub_deep(text) == text


def test_the_result_of_a_json_text_has_a_limit() -> None:
    scrubber = Scrubber()
    # Python writes 1e15 with 18 characters.
    text = '{"password":1,"a":[' + ",".join(["1e9"] * 5000) + "]}"
    assert len(scrubber.scrub_body(text)) <= 4 * len(text) + 1000
    text = '{"password":1,"a":[' + ",".join(["1e15"] * 5000) + "]}"
    assert len(scrubber.scrub_body(text)) <= 4 * len(text) + 1000


def test_the_time_of_nested_json_does_not_double_with_each_level() -> None:
    scrubber = Scrubber()

    def seconds() -> float:
        start = time.process_time()
        scrubber.scrub_deep(nest(24, "password=x", plain=False))
        return time.process_time() - start

    assert min(seconds() for _ in range(3)) < 0.2


def test_the_cache_of_keys_keeps_no_long_key() -> None:
    scrubber = Scrubber()
    for number in range(50):
        assert not scrubber.is_sensitive(f"{'name' * 100}{number}")
    assert scrubber._rule.cache_info().currsize == 0

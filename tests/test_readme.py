"""Runs each Python example of README.md."""

from __future__ import annotations

import logging
import re
import signal
from collections.abc import Iterator
from types import SimpleNamespace
from typing import Any
from unittest import mock

import pytest

import mothtrap

from .conftest import ROOT

README = (ROOT / "README.md").read_text(encoding="utf-8")
EXAMPLES = [
    re.sub(r"^   ", "", code, flags=re.M) if code.startswith("   ") else code
    for code in re.findall(r"^ *```python\n(.*?)^ *```", README, flags=re.M | re.S)
]


class CardDeclined(Exception):
    pass


def decline(*args: Any) -> None:
    raise CardDeclined("no money")


def checkout() -> None:
    try:
        decline()
    except CardDeclined:
        mothtrap.capture_exception()


@pytest.fixture
def clean_logging() -> Iterator[None]:
    root = logging.getLogger()
    before = list(root.handlers), root.level
    yield
    root.handlers[:], level = before
    root.setLevel(level)
    logging.getLogger("billing").handlers.clear()


@pytest.fixture
def clean_signals() -> Iterator[None]:
    before = signal.getsignal(signal.SIGTERM)
    yield
    signal.signal(signal.SIGTERM, before)


def names() -> dict[str, Any]:
    """The names that the examples take from the app."""
    return {
        "logging": logging,
        "mothtrap": mothtrap,
        "payments": SimpleNamespace(charge=decline),
        "order": SimpleNamespace(id=7),
        "user": SimpleNamespace(id=3),
        "job": SimpleNamespace(name="mail", attempts=1, run=lambda: None),
        "application": lambda environ, start_response: [],
        "app": lambda scope, receive, send: None,
        "checkout": checkout,
        "send_mail": lambda order_id: None,
    }


def test_the_readme_has_examples() -> None:
    assert len(EXAMPLES) >= 11


@pytest.mark.usefixtures("clean_logging", "clean_signals")
@pytest.mark.parametrize("code", EXAMPLES, ids=[str(n) for n in range(len(EXAMPLES))])
def test_an_example_runs(code: str, sdk: mothtrap.MemoryTransport) -> None:
    for framework in ("flask", "fastapi"):
        if framework in code:
            pytest.importorskip(framework)
    # Flask looks for the file of the module.
    found = {**names(), "__name__": __name__}
    real = mothtrap.init

    def init(**options: Any) -> Any:
        options.setdefault("transport", sdk)
        return real(**{**options, "register_error_handlers": False})

    with mock.patch.object(mothtrap, "init", init):
        exec(compile(code, "README.md", "exec"), found)  # noqa: S102
        if "def run_job" in code:
            found["run_job"](found["job"])
        for name, value in list(found.items()):
            if name.startswith("test_"):
                value()
    if "payments.charge" in code:
        assert mothtrap.flush(5)
        assert len(sdk.events) == 3
        assert sdk.events[-1]["fingerprint"] == ["payments", "{{ default }}"]


def test_the_handler_example_keeps_the_console_output(
    tmp_path: Any,
) -> None:
    from .test_integrations import run_script

    [code] = [code for code in EXAMPLES if "MothtrapHandler(" in code]
    result = run_script(
        tmp_path,
        "mothtrap.init(transport=Print())\n"
        + code
        + "\nlogging.getLogger('billing').warning('low')\n",
    )
    assert "low" in result.stderr, result.stderr
    assert result.stdout.count("SENT") == 1


@pytest.mark.usefixtures("clean_logging")
def test_the_error_handler_example_with_an_http_middleware(
    memory: mothtrap.MemoryTransport,
) -> None:
    pytest.importorskip("fastapi")
    from fastapi.testclient import TestClient
    from starlette.exceptions import HTTPException

    from mothtrap.integrations.asgi import MothtrapASGIMiddleware

    [code] = [code for code in EXAMPLES if "exception_handler(HTTPException)" in code]
    found: dict[str, Any] = {}
    exec(compile(code, "README.md", "exec"), found)  # noqa: S102
    app = found["app"]
    mothtrap.init(
        transport=memory, logging_event_level=logging.ERROR, register_error_handlers=False
    )

    async def outer(request: Any, call_next: Any) -> Any:
        return await call_next(request)

    async def view(status: int) -> None:
        raise HTTPException(status)

    async def logged() -> None:
        try:
            raise KeyError("database")
        except KeyError as error:
            logging.getLogger("tests.shop").exception("no database")
            raise HTTPException(500) from error

    app.get("/logged")(logged)
    app.get("/{status}")(view)
    app.middleware("http")(outer)
    app.add_middleware(MothtrapASGIMiddleware)
    client = TestClient(app, raise_server_exceptions=False)
    assert [client.get(f"/{status}").status_code for status in (404, 500)] == [404, 500]
    assert mothtrap.flush(5)
    [event] = memory.events
    assert event["exceptions"][0]["type"] == "HTTPException"
    assert event["request"]["url"].endswith("/500")
    # The log line already sent the cause.
    assert client.get("/logged").status_code == 500
    assert mothtrap.flush(5)
    [_, event] = memory.events
    assert event["exceptions"][0]["type"] == "KeyError"

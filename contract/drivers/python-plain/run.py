"""The python-plain driver of the contract suite.

The runner gives the scenario name as the last argument. The driver prints
one JSON line at the end. The README of the contract suite in
mothtrap-protocol describes what each scenario does.
"""

from __future__ import annotations

import builtins
import inspect
import json
import logging
import os
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.request
from collections.abc import Callable, Iterable
from typing import Any
from wsgiref.simple_server import WSGIRequestHandler, make_server

from in_app_helper import in_app_helper_fail

import mothtrap
from mothtrap._request import RequestInfo
from mothtrap.integrations.wsgi import MothtrapWSGIMiddleware
from mothtrap.options import build_options

HERE = os.path.dirname(os.path.abspath(__file__))
FLUSH = 30.0
output: dict[str, Any] = {"ok": True}
lines: dict[str, int] = {}


def env(name: str) -> str:
    return os.environ.get("MOTHTRAP_" + name, "")


def client(**options: Any) -> mothtrap.Client:
    values: dict[str, Any] = {
        "url": env("URL"),
        "key": env("SERVER_KEY"),
        "register_error_handlers": False,
        "logging_breadcrumb_level": None,
    }
    if env("OUTAGE_PAUSE_MS"):
        values["outage_pause"] = outage_pause()
    values.update(options)
    return mothtrap.init(**values)


def outage_pause() -> float:
    """The length of the outage pause in seconds. The runner makes it short."""
    return float(env("OUTAGE_PAUSE_MS") or 60_000) / 1000


def line_after_this() -> int:
    frame = inspect.currentframe()
    caller = frame.f_back if frame is not None else None
    return caller.f_lineno + 1 if caller is not None else 0


def contract_inner() -> None:
    lines["inner"] = line_after_this()
    raise RuntimeError("contract frame_names")


def contract_outer() -> None:
    lines["outer"] = line_after_this()
    contract_inner()


def contract_fail(message: str) -> None:
    raise RuntimeError(message)


class QuietHandler(WSGIRequestHandler):
    def log_message(self, format: str, *args: Any) -> None:
        pass


def web_request(scenario: str, headers: dict[str, str], body: bytes) -> None:
    """Runs a wsgiref app with the WSGI middleware and sends one request to it."""

    def app(environ: dict[str, Any], start_response: Callable[..., Any]) -> Iterable[bytes]:
        raise RuntimeError("contract " + scenario)

    server = make_server("127.0.0.1", 0, MothtrapWSGIMiddleware(app), handler_class=QuietHandler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    request = urllib.request.Request(
        f"http://127.0.0.1:{server.server_port}/checkout/77?coupon=summer",
        data=body,
        headers=headers,
        method="POST",
    )
    try:
        urllib.request.urlopen(request, timeout=10).read()  # noqa: S310
    except urllib.error.HTTPError:
        pass
    server.shutdown()
    server.server_close()


def exception_basic() -> None:
    # An uncaught exception ends the process with code 1. Thus a child
    # process raises it, and this driver checks only that it ran.
    subprocess.run([sys.executable, os.path.join(HERE, "uncaught.py")], check=False, timeout=60)


def handled_exception() -> None:
    client()
    try:
        contract_fail("contract handled_exception")
    except RuntimeError as error:
        mothtrap.capture_exception(error)
    mothtrap.flush(FLUSH)


def frame_names() -> None:
    client()
    try:
        contract_outer()
    except RuntimeError as error:
        mothtrap.capture_exception(error)
    mothtrap.flush(FLUSH)
    output["expect"] = {
        "frames": [
            {"function": "contract_inner", "line": lines["inner"]},
            {"function": "contract_outer", "line": lines["outer"]},
        ]
    }


def exception_chain() -> None:
    client()
    try:
        try:
            raise ValueError("inner")
        except ValueError as cause:
            raise LookupError("outer") from cause
    except LookupError as error:
        mothtrap.capture_exception(error)
    mothtrap.flush(FLUSH)


def chain_cause() -> None:
    try:
        raise ValueError("chain cause inner")
    except ValueError as cause:
        raise LookupError("chain cause outer") from cause


def chain_context() -> None:
    try:
        raise ValueError("chain context inner")
    except ValueError:
        raise LookupError("chain context outer")  # noqa: B904 - the scenario needs __context__


def chain_mixed() -> None:
    try:
        try:
            raise KeyError("chain mixed first")
        except KeyError as cause:
            raise ValueError("chain mixed second") from cause
    except ValueError:
        raise LookupError("chain mixed third")  # noqa: B904 - the scenario needs __context__


def chain_suppressed() -> None:
    try:
        raise ValueError("chain suppressed inner")
    except ValueError:
        raise LookupError("chain suppressed outer") from None


def exception_chain_source() -> None:
    client()
    cases: list[tuple[Callable[[], None], str, list[str]]] = [
        (chain_cause, "chain cause outer", ["__cause__"]),
        (chain_context, "chain context outer", ["__context__"]),
        (chain_mixed, "chain mixed third", ["__context__", "__cause__"]),
        (chain_suppressed, "chain suppressed outer", []),
    ]
    for run, _, _ in cases:
        try:
            run()
        except LookupError as error:
            mothtrap.capture_exception(error)
    mothtrap.flush(FLUSH)
    output["expect"] = {
        "chains": [{"message": message, "sources": sources} for _, message, sources in cases]
    }


def exception_group() -> None:
    # Python 3.10 has no ExceptionGroup. The contract job runs Python 3.13.
    group_class = getattr(builtins, "ExceptionGroup", None)
    if group_class is None:
        print("This scenario needs Python 3.11 or later.", file=sys.stderr)
        sys.exit(1)
    client()
    group = group_class("group", [ValueError("first"), TypeError("second")])
    try:
        raise group
    except BaseException as error:
        mothtrap.capture_exception(error)
    mothtrap.flush(FLUSH)


def in_app_rule_caller() -> None:
    in_app_helper_fail()


def in_app_rule() -> None:
    # The driver folder is a path entry. The helper is a module entry.
    client(in_app_include=[HERE + os.sep], in_app_exclude=["in_app_helper"])
    try:
        in_app_rule_caller()
    except RuntimeError as error:
        mothtrap.capture_exception(error)
    mothtrap.flush(FLUSH)
    output["expect"] = {
        "frames": [
            {"function": "in_app_helper_fail", "in_app": False},
            {"function": "in_app_rule_caller", "in_app": True},
            {"function": "in_app_rule", "in_app": True},
        ]
    }


def message_template() -> None:
    client()
    mothtrap.capture_message("Order {order} failed", "error", {"order": 42})
    mothtrap.flush(FLUSH)


def log_levels() -> None:
    client()
    for level in ("debug", "info", "warning", "error", "critical", "fatal"):
        mothtrap.capture_message(f"A {level} message", level)
    mothtrap.flush(FLUSH)


def simple_message(text: str, **options: Any) -> None:
    client(**options)
    mothtrap.capture_message(text)
    mothtrap.flush(FLUSH)


def user_check(**options: Any) -> None:
    client(**options)
    # The SDK finds this user itself, as the Django integration does.
    found = {"id": 42, "email": "ana@example.com", "name": "Ana"}
    info = RequestInfo(request={"method": "GET"}, user=found)
    mothtrap.get_current_scope().set_request_factory(lambda: info)
    mothtrap.capture_message("User check")
    mothtrap.flush(FLUSH)


def request_allow_list() -> None:
    client()
    web_request(
        "request_allow_list",
        {
            "Authorization": "Bearer secret-auth-token",
            "Cookie": "session=session-secret-cookie",
            "X-Custom": "custom",
            "Accept": "text/html",
            "User-Agent": "contract",
            "Content-Type": "application/json",
        },
        b'{"name":"Ana"}',
    )
    mothtrap.flush(FLUSH)


def pii_server_scrub() -> None:
    client(request_body="always")
    web_request(
        "pii_server_scrub",
        {
            "Authorization": "Bearer secret-auth-token",
            "Cookie": "session=session-secret-cookie",
            "Content-Type": "application/json",
        },
        b'{"email":"ana@example.com","password":"hunter2-secret"}',
    )
    mothtrap.flush(FLUSH)


def breadcrumbs_context() -> None:
    client()
    mothtrap.add_breadcrumb("first step", "app")
    time.sleep(0.002)
    mothtrap.add_breadcrumb("second step", "app")
    mothtrap.set_tag("contract", "yes")
    mothtrap.set_context("order", {"id": 7})
    mothtrap.capture_message("Breadcrumbs check")
    mothtrap.flush(FLUSH)


def fingerprint_override() -> None:
    client()
    mothtrap.set_fingerprint(["contract-group"])
    mothtrap.capture_exception(RuntimeError("first"))
    mothtrap.capture_exception(LookupError("second"))
    mothtrap.flush(FLUSH)


def dedupe() -> None:
    client()
    last: BaseException | None = None
    for _ in range(10):
        try:
            contract_fail("contract dedupe")
        except RuntimeError as error:
            mothtrap.capture_exception(error)
            last = error
    mothtrap.capture_exception(last)
    mothtrap.flush(FLUSH)


def batching() -> None:
    client()
    for number in (1, 2, 3):
        mothtrap.capture_message(f"Item {number}")
    mothtrap.flush(FLUSH)


def gzip_body() -> None:
    client()
    mothtrap.set_extra("text", "x" * 1000)
    mothtrap.set_extra("more", "y" * 1000)
    mothtrap.capture_message("Large")
    mothtrap.flush(FLUSH)


def one_flush_each(prefix: str, count: int, **options: Any) -> None:
    client(**options)
    for number in range(1, count + 1):
        mothtrap.capture_message(f"{prefix} {number}")
        mothtrap.flush(FLUSH)


def invalid_key() -> None:
    errors: list[str] = []
    client(key=env("DISABLED_SERVER_KEY"), logger=errors.append)
    for number in (1, 2, 3):
        mothtrap.capture_message(f"Disabled {number}")
        mothtrap.flush(FLUSH)
    output["sdk_errors"] = len(errors)


def too_large() -> None:
    client()
    for number in (1, 2, 3, 4):
        with mothtrap.new_scope() as scope:
            scope.set_extra("a", "a" * 1000)
            scope.set_extra("b", "b" * 1000)
            scope.set_extra("c", "c" * 1000)
            mothtrap.capture_message(f"Large {number}")
    mothtrap.flush(FLUSH)


def payload_budget() -> None:
    client()
    deep: Any = "leaf"
    for index in range(20):
        deep = {f"level{index}": deep}
    mothtrap.set_extra("deep", deep)
    mothtrap.set_extra("wide", {f"key{index}": "v" * 2000 for index in range(2000)})
    mothtrap.set_extra("long", "x" * 1_000_000)
    mothtrap.set_extra("list", list(range(10_000)))
    mothtrap.capture_message("Budget")
    mothtrap.flush(FLUSH)


def queue_job() -> None:
    client()
    for job in ("FirstJob", "SecondJob"):
        # A worker gives each job its own scope, so no data of one job goes
        # into the event of the next job.
        with mothtrap.isolation_scope():
            mothtrap.set_context("job", {"name": job, "queue": "default", "attempts": 1})
            mothtrap.set_transaction(job)
            if job == "FirstJob":
                mothtrap.add_breadcrumb("first-job-crumb", "queue.job")
            try:
                contract_fail(f"{job} failed")
            except RuntimeError as error:
                mothtrap.capture_exception(error, mechanism={"type": "queue", "handled": False})
    mothtrap.flush(FLUSH)


def log_no_double() -> None:
    client(logging_event_level=logging.ERROR)
    log = logging.getLogger("contract")
    try:
        contract_fail("contract log_no_double")
    except RuntimeError as error:
        mothtrap.capture_exception(error)
        log.exception("The order failed")
    mothtrap.flush(FLUSH)


def sdk_never_throws() -> None:
    cases = []
    timeout = 2.0
    for name, url in (("down", env("DOWN_URL")), ("slow", env("URL")), ("html", env("URL"))):
        started = time.monotonic()
        ok = True
        try:
            options = build_options(url=url, key=env("SERVER_KEY"), logger=lambda message: None)
            one = mothtrap.Client(options)
            one.capture_message(f"Never throws {name}")
            one.flush(timeout)
        except Exception:
            ok = False
        cases.append({"name": name, "ms": round((time.monotonic() - started) * 1000), "ok": ok})
    output["timeout_ms"] = int(timeout * 1000)
    output["cases"] = cases


def send(*texts: str) -> None:
    """Sends each message with one capture and one flush."""
    for text in texts:
        mothtrap.capture_message(text)
        mothtrap.flush(FLUSH)


def wait_for_the_pause() -> None:
    time.sleep(outage_pause() + 0.5)


def outage_client() -> None:
    client(logger=lambda message: None)


def outage_paused() -> None:
    outage_client()
    send("outage first")
    started = time.monotonic()
    send("outage paused 1", "outage paused 2", "outage paused 3")
    output["paused_ms"] = round((time.monotonic() - started) * 1000)


def outage_probe() -> None:
    outage_client()
    send("outage first")
    wait_for_the_pause()
    send("outage probe", "outage paused 1", "outage paused 2")


def outage_recovery() -> None:
    outage_client()
    send("outage first", "outage paused 1")
    wait_for_the_pause()
    send("outage back 1", "outage back 2", "outage back 3")


def outage_foreign_refusal() -> None:
    outage_client()
    send("outage first", "outage paused 1")
    wait_for_the_pause()
    send("outage probe", "outage paused 2")
    wait_for_the_pause()
    send("outage back")


def outage_queue() -> None:
    outage_client()
    mothtrap.capture_message("outage first")
    first = threading.Thread(target=mothtrap.flush, args=(FLUSH,))
    first.start()
    time.sleep(0.2)
    for number in (1, 2, 3):
        mothtrap.capture_message(f"outage waiting {number}")
    first.join()
    wait_for_the_pause()
    send("outage back")


SCENARIOS: dict[str, Callable[[], None]] = {
    "exception_basic": exception_basic,
    "handled_exception": handled_exception,
    "frame_names": frame_names,
    "exception_chain": exception_chain,
    "exception_chain_source": exception_chain_source,
    "exception_group": exception_group,
    "in_app_rule": in_app_rule,
    "message_template": message_template,
    "log_levels": log_levels,
    "release_environment": lambda: simple_message("Release check"),
    "user_default": user_check,
    "user_opt_in": lambda: user_check(send_user_email=True),
    "request_allow_list": request_allow_list,
    "pii_server_scrub": pii_server_scrub,
    "breadcrumbs_context": breadcrumbs_context,
    "fingerprint_override": fingerprint_override,
    "dedupe": dedupe,
    "batching": batching,
    "gzip": gzip_body,
    "idempotent_retry": lambda: simple_message("Retry me"),
    "retry_5xx": lambda: simple_message("Retry me"),
    "retry_after": lambda: simple_message("Retry me later"),
    "retry_limit": lambda: simple_message("Never accepted", logger=lambda message: None),
    "rate_limit": lambda: one_flush_each("Limited", 4),
    "unsupported_type": lambda: one_flush_each("Unsupported", 2),
    "unsupported_type_legacy_header": lambda: one_flush_each("Unsupported", 2),
    "protocol_header": lambda: simple_message("Protocol check"),
    "invalid_key": invalid_key,
    "too_large": too_large,
    "payload_budget": payload_budget,
    "queue_job": queue_job,
    "log_no_double": log_no_double,
    "sdk_never_throws": sdk_never_throws,
    "outage_pause": outage_paused,
    "outage_proxy_error": outage_paused,
    "outage_probe": outage_probe,
    "outage_recovery": outage_recovery,
    "outage_html_answer": outage_recovery,
    "outage_redirect": outage_recovery,
    "outage_large_answer": outage_recovery,
    "outage_retry_after": outage_recovery,
    "outage_key_refused": outage_recovery,
    "outage_foreign_refusal": outage_foreign_refusal,
    "outage_queue": outage_queue,
}


def main() -> int:
    scenario = sys.argv[-1] if len(sys.argv) > 1 else ""
    run = SCENARIOS.get(scenario)
    if run is None:
        print(f"Unknown scenario: {scenario}", file=sys.stderr)
        return 2
    run()
    print(json.dumps(output))
    return 0


if __name__ == "__main__":
    sys.exit(main())

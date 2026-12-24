"""Tests of the RQ integration. The worker is real, and Redis is not there."""

from __future__ import annotations

import json
import logging
import os
import signal
import subprocess
import sys
import textwrap
import time
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest
from redis import Redis
from rq import Worker
from rq.job import Job, JobStatus, get_current_job

import mothtrap
from mothtrap.integrations import rq as integration
from mothtrap.scope import get_current_scope

from .conftest import ROOT, SERVER_KEY, events, only_event
from .test_outage import tcp_server
from .test_processes import mothtrap_server

pytestmark = pytest.mark.skipif(not hasattr(os, "fork"), reason="RQ needs fork()")

PRIVATE = "-".join(["private", "value"])

# It replaces only the methods that write to Redis.
WORKER = """
import inspect
from redis import Redis
from rq import Worker
from rq.job import Job
from rq.queue import Queue

connection = Redis(port=1)
queue = Queue("mail", connection=connection)
for name in (
    "prepare_job_execution", "handle_execution_ended", "handle_job_success", "handle_job_failure"
):
    if hasattr(Worker, name):
        setattr(Worker, name, lambda self, *args, **options: None)
Worker.execution = None
Job.heartbeat = lambda self, *args, **options: None
Redis.persist = lambda self, key: None  # Only RQ 1 and 2 call it here.

def make_job(function, *args, **options):
    return Job.create(function, args, connection=connection, origin="mail", **options)

def make_worker():
    return Worker([queue], connection=connection, prepare_for_work=False)

def perform(job):
    # RQ 1 and 2 have no execution.
    size = len(inspect.signature(Worker.perform_job).parameters)
    make_worker().perform_job(*[job, queue, None][: size - 1])
"""
names: dict[str, Any] = {}
exec(WORKER, names)  # noqa: S102
make_job, make_worker, perform = names["make_job"], names["make_worker"], names["perform"]


@pytest.fixture(autouse=True)
def clean_integration(clean_state: None, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(integration, "_explicit", False)
    monkeypatch.setattr(integration, "_before", None)


@pytest.fixture
def rq(memory: mothtrap.MemoryTransport) -> Iterator[mothtrap.MemoryTransport]:
    mothtrap.init(transport=memory, logging_event_level=logging.ERROR)
    yield memory
    mothtrap.init(transport=memory, register_error_handlers=False)


def fail(kind: str = "") -> None:
    mothtrap.set_tag("leak", 1)
    mothtrap.set_user({"id": "leak"})
    mothtrap.add_breadcrumb("leak")
    raise ValueError("no")


done: list[int] = []


def succeed() -> None:
    done.append(1)
    mothtrap.set_tag("leak", 1)


def stop() -> None:
    raise SystemExit(3)


def loop() -> None:
    end = time.monotonic() + 10
    while time.monotonic() < end:
        mothtrap.add_breadcrumb("x")


def test_a_failed_job_makes_one_event(rq: mothtrap.MemoryTransport) -> None:
    job = make_job(fail, PRIVATE)
    perform(job)
    event = only_event(rq)
    assert event["transaction"] == "tests.test_rq.fail"
    assert event["tags"] == {"rq_job_id": job.id, "leak": "1"}
    assert event["contexts"]["job"] == {
        "name": "tests.test_rq.fail",
        "id": job.id,
        "queue": "mail",
    }
    assert event["exceptions"][0]["mechanism"] == {"type": "rq", "handled": False}
    assert "fingerprint" not in event
    assert PRIVATE not in json.dumps(event)


def test_a_job_leaves_nothing_for_the_next_one(rq: mothtrap.MemoryTransport) -> None:
    mothtrap.set_tag("service", "shop")
    before = get_current_scope()
    for function in (fail, succeed, stop):
        perform(make_job(function))
        assert get_current_scope() is before
    assert before.tags == {"service": "shop"}
    last = events(rq)[-1]
    assert last["exceptions"][0]["type"] == "SystemExit"
    assert set(last["tags"]) == {"service", "rq_job_id"}
    assert "user" not in last
    assert "breadcrumbs" not in last


def test_a_job_makes_the_event_when_no_retry_is_left(rq: mothtrap.MemoryTransport) -> None:
    worker, job, error = make_worker(), make_job(fail), ValueError("no")
    job.retries_left = 1  # RQ 3 calls the method before it takes the retry.
    worker.handle_exception(job, ValueError, error, None)
    job.retries_left = 0  # RQ 1 and 2 call it after that.
    job._status = JobStatus.SCHEDULED
    worker.handle_exception(job, ValueError, error, None)
    assert events(rq) == []
    job._status = JobStatus.FAILED
    worker.handle_exception(job, ValueError, error, None)
    assert len(events(rq)) == 1


def test_the_sdk_does_not_stop_the_time_limit(rq: mothtrap.MemoryTransport) -> None:
    started = time.monotonic()
    perform(make_job(loop, timeout=1))
    assert time.monotonic() - started < 5
    event = only_event(rq)
    assert event["fingerprint"] == ["JobTimeoutException", "tests.test_rq.loop"]


def test_a_lost_child_process_makes_one_event(rq: mothtrap.MemoryTransport) -> None:
    job = make_job(fail, PRIVATE)
    job._status = JobStatus.STARTED
    make_worker().handle_work_horse_killed(job, 1, signal.SIGKILL.value, None)
    event = only_event(rq)
    error = event["exceptions"][0]
    assert error["type"] == "LostWorkHorseError"
    assert error["message"] == "The child process of the job ended with signal 9."
    assert event["transaction"] == "tests.test_rq.fail"
    assert event["fingerprint"] == ["LostWorkHorseError", "tests.test_rq.fail"]
    assert PRIVATE not in json.dumps(event)
    job.retries_left = 1
    make_worker().handle_work_horse_killed(job, 1, signal.SIGKILL.value, None)
    assert len(events(rq)) == 1


def test_the_worker_process_does_not_read_the_data_of_a_job(
    rq: mothtrap.MemoryTransport,
) -> None:
    job = Job("j-1", connection=Redis(port=1))
    job.data = b"not a pickle"
    make_worker().handle_work_horse_killed(job, retpid=1, ret_val=3 << 8, rusage=None)
    event = only_event(rq)
    assert event["transaction"] == "unknown"
    assert event["exceptions"][0]["message"].endswith("exit code 3.")


def test_the_lines_of_the_worker_give_no_arguments(rq: mothtrap.MemoryTransport) -> None:
    logger = logging.getLogger("rq.worker")
    logger.setLevel(logging.INFO)
    try:
        logger.info("mail: send(%r)", PRIVATE)
        logger.warning("a warning")
        mothtrap.capture_message("x")
    finally:
        logger.setLevel(logging.NOTSET)
    crumbs = [crumb["message"] for crumb in only_event(rq)["breadcrumbs"]]
    assert crumbs == ["a warning"]


def test_the_integration_is_off_without_the_error_handlers(
    memory: mothtrap.MemoryTransport,
) -> None:
    mothtrap.init(transport=memory, register_error_handlers=False)
    perform(make_job(fail))
    assert events(memory) == []
    integration.setup()
    perform(make_job(fail))
    assert len(events(memory)) == 1


def test_a_fault_of_the_sdk_does_not_stop_the_worker(
    rq: mothtrap.MemoryTransport, monkeypatch: pytest.MonkeyPatch
) -> None:
    def rise(*args: object) -> Any:
        raise RuntimeError("SDK")

    done.clear()
    for name in ("_job_scope", "_has_retry", "_send"):
        monkeypatch.setattr(integration, name, rise)
    perform(make_job(succeed))
    perform(make_job(fail))
    make_worker().handle_work_horse_killed(make_job(fail), 1, 9, None)
    assert done == [1]


late = mothtrap.MemoryTransport()


def start_sdk() -> None:
    mothtrap.init(transport=late)
    mothtrap.set_tag("leak", 1)
    assert get_current_job() is not None
    raise ValueError("late")


def test_a_job_can_start_the_sdk() -> None:
    """The command ``rq worker`` imports the module of the job in the job."""
    jobs = [make_job(start_sdk), make_job(fail)]
    try:
        perform(jobs[0])
        assert get_current_scope().tags == {}
        perform(jobs[1])
        first, second = events(late)
    finally:
        mothtrap.init(transport=late, register_error_handlers=False)
    assert first["transaction"] == "tests.test_rq.start_sdk"
    assert first["tags"]["rq_job_id"] == jobs[0].id
    assert second["tags"]["rq_job_id"] == jobs[1].id


# A real child process


def child(tmp_path: Path, url: str, jobs: str, module: str = "") -> float:
    """Runs the jobs as the default worker does it, and returns the time of all of them."""
    start = f"import mothtrap\nmothtrap.init({url!r}, {SERVER_KEY!r}, shutdown_timeout=1.0)\n"
    (tmp_path / "jobs.py").write_text(
        (start if module else "import mothtrap\n")
        + "def fail(): raise ValueError('no')\n"
        + "def tell(): mothtrap.capture_message('told')\n"
        + "def succeed(): pass\n"
    )
    script = tmp_path / "worker.py"
    script.write_text(
        WORKER
        + ("" if module else start)
        + textwrap.dedent(f"""
            import os, time
            started = time.monotonic()
            for name in {jobs.split()}:
                pid = os.fork()
                if pid == 0:
                    make_worker().main_work_horse(make_job("jobs." + name), queue)
                os.waitpid(pid, 0)
            print(time.monotonic() - started)
        """)
    )
    result = subprocess.run(
        [sys.executable, str(script)],
        capture_output=True,
        text=True,
        timeout=60,
        env={**os.environ, "PYTHONPATH": f"{ROOT / 'src'}{os.pathsep}{tmp_path}"},
    )
    assert result.returncode == 0, result.stderr
    return float(result.stdout)


@pytest.mark.parametrize("module", ["", "jobs"])
def test_a_child_sends_its_events_before_it_ends(tmp_path: Path, module: str) -> None:
    with mothtrap_server() as (url, found):
        child(tmp_path, url, "fail succeed tell fail", module)
    assert [event["transaction"] for event in found] == ["jobs.fail", "jobs.tell", "jobs.fail"]


def test_an_outage_stops_only_the_first_child(tmp_path: Path) -> None:
    with tcp_server(lambda connection: time.sleep(5)) as url:
        assert 0.9 < child(tmp_path, url, "fail fail fail fail") < 3.6


def test_the_methods_are_wrapped_one_time(rq: mothtrap.MemoryTransport) -> None:
    before = Worker.perform_job
    mothtrap.init(transport=rq, logging_event_level=logging.ERROR)
    integration.setup()
    assert Worker.perform_job is before

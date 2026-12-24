"""Tests of the failed asyncio tasks that no code awaits."""

from __future__ import annotations

import asyncio
import gc
import json
import logging
from typing import Any

import pytest

import mothtrap
from mothtrap.integrations.logging import MothtrapHandler

from .conftest import events, only_event


async def fail(text: str = "no") -> None:
    mothtrap.set_tag("task", "yes")
    raise ValueError(text)


def leave_one(make: Any = fail, before: Any = None) -> None:
    """Starts a task that fails, and removes it with no await."""

    async def main() -> None:
        if before is not None:
            before(asyncio.get_running_loop())
        task = asyncio.create_task(make())
        await asyncio.sleep(0)
        await asyncio.sleep(0)
        del task
        gc.collect()

    asyncio.run(main())
    gc.collect()


@pytest.mark.parametrize("level", [None, logging.ERROR])
def test_a_failed_task_makes_one_event(memory: mothtrap.MemoryTransport, level: int | None) -> None:
    mothtrap.init(transport=memory, logging_event_level=level)
    leave_one()
    event = only_event(memory)
    [error] = event["exceptions"]
    assert (error["type"], error["message"]) == ("ValueError", "no")
    assert error["mechanism"] == {"type": "asyncio", "handled": False}
    assert (event["level"], event["logger"]) == ("error", "asyncio")


def test_the_event_has_no_data_of_the_current_request(memory: mothtrap.MemoryTransport) -> None:
    mothtrap.init(transport=memory, tags={"service": "shop"})
    mothtrap.get_global_scope().set_tag("global", "yes")
    with mothtrap.isolation_scope():
        mothtrap.set_user({"id": "other"})
        mothtrap.set_tag("leak", "yes")
        mothtrap.set_transaction("GET /leak")
        mothtrap.add_breadcrumb("leak")
        leave_one()
    event = only_event(memory)
    assert event["tags"] == {"service": "shop", "global": "yes"}
    assert not {"user", "transaction", "breadcrumbs"} & set(event)


@pytest.mark.parametrize(
    "options",
    [
        {"asyncio_task_errors": False},
        {"register_error_handlers": False},
        {"ignore_loggers": ["asyncio"]},
        {"ignore_exceptions": [ValueError]},
    ],
)
def test_the_options_that_turn_it_off(
    memory: mothtrap.MemoryTransport, options: dict[str, Any]
) -> None:
    mothtrap.init(transport=memory, **options)
    leave_one()
    assert events(memory) == []


def test_with_the_option_off_the_log_level_applies(memory: mothtrap.MemoryTransport) -> None:
    mothtrap.init(transport=memory, asyncio_task_errors=False, logging_event_level=logging.ERROR)
    leave_one()
    mechanism = only_event(memory)["exceptions"][0]["mechanism"]
    assert mechanism == {"type": "logging", "handled": True}


def test_it_works_with_no_log_integration(memory: mothtrap.MemoryTransport) -> None:
    client = mothtrap.init(
        transport=memory, logging_breadcrumb_level=None, logging_event_level=None
    )
    logging.getLogger("shop").error("no event and no breadcrumb")
    leave_one()
    event = only_event(memory)
    assert "breadcrumbs" not in event
    assert "logging" not in client.integration_names
    assert "asyncio" in client.integration_names


def test_a_handler_of_the_app_gives_no_second_event(memory: mothtrap.MemoryTransport) -> None:
    mothtrap.init(transport=memory)
    handler = MothtrapHandler()
    logging.getLogger().addHandler(handler)
    try:
        leave_one()
    finally:
        logging.getLogger().removeHandler(handler)
    assert only_event(memory)["exceptions"][0]["mechanism"]["type"] == "asyncio"


def test_an_exception_that_the_task_captured(memory: mothtrap.MemoryTransport) -> None:
    async def task() -> None:
        try:
            raise ValueError("no")
        except ValueError as error:
            mothtrap.capture_exception(error)
            raise

    mothtrap.init(transport=memory)
    with mothtrap.isolation_scope():
        leave_one(task)
    assert only_event(memory)["exceptions"][0]["mechanism"]["handled"] is True


def test_the_exception_handler_of_the_app_stays(memory: mothtrap.MemoryTransport) -> None:
    seen: list[dict[str, Any]] = []

    def set_handler(loop: asyncio.AbstractEventLoop) -> None:
        loop.set_exception_handler(lambda _, context: seen.append(context))

    mothtrap.init(transport=memory)
    leave_one(before=set_handler)
    assert [type(context["exception"]) for context in seen] == [ValueError]
    assert events(memory) == []


def test_a_task_that_the_app_awaits_or_cancels_makes_no_event(
    memory: mothtrap.MemoryTransport,
) -> None:
    async def main() -> None:
        await asyncio.gather(fail(), return_exceptions=True)
        task = asyncio.create_task(asyncio.sleep(10))
        await asyncio.sleep(0)
        task.cancel()

    mothtrap.init(transport=memory)
    asyncio.run(main())
    gc.collect()
    assert "ValueError" not in json.dumps(events(memory))
    assert events(memory) == []

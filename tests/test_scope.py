"""Tests of the scopes: the data of one thread, task or request stays in it."""

from __future__ import annotations

import asyncio
import contextvars
import dataclasses
import threading
from collections.abc import Callable, Iterator
from concurrent.futures import ThreadPoolExecutor
from typing import Any

import pytest

import mothtrap
from mothtrap.scope import Scope, get_current_scope, use_scope, writable_scope

from .conftest import events, only_event


def by_message(memory: mothtrap.MemoryTransport) -> dict[str, dict[str, Any]]:
    return {event["message"]["formatted"]: event for event in events(memory)}


def crumbs(event: dict[str, Any]) -> list[str]:
    return [crumb["message"] for crumb in event.get("breadcrumbs", [])]


def test_threads_do_not_share_the_user_or_the_breadcrumbs(sdk: mothtrap.MemoryTransport) -> None:
    barrier = threading.Barrier(4)

    def work(number: int) -> None:
        mothtrap.set_user({"id": number})
        mothtrap.add_breadcrumb(f"crumb of {number}")
        barrier.wait()
        mothtrap.capture_message(f"thread {number}")

    threads = [threading.Thread(target=work, args=(number,)) for number in range(4)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    found = by_message(sdk)
    for number in range(4):
        event = found[f"thread {number}"]
        assert event["user"] == {"id": number}
        assert crumbs(event) == [f"crumb of {number}"]


def test_a_thread_pool_with_one_scope_for_each_job(sdk: mothtrap.MemoryTransport) -> None:
    def job(number: int) -> None:
        with mothtrap.isolation_scope():
            mothtrap.set_tag("job", str(number))
            if number == 0:
                mothtrap.add_breadcrumb("only in job 0")
            mothtrap.capture_message(f"job {number}")

    with ThreadPoolExecutor(max_workers=1) as pool:
        list(pool.map(job, range(3)))
    found = by_message(sdk)
    assert crumbs(found["job 0"]) == ["only in job 0"]
    assert crumbs(found["job 1"]) == []
    assert found["job 2"]["tags"] == {"job": "2"}


def test_asyncio_tasks_do_not_share_the_user_or_the_breadcrumbs(
    sdk: mothtrap.MemoryTransport,
) -> None:
    async def handle(number: int) -> None:
        mothtrap.set_user({"id": number})
        mothtrap.add_breadcrumb(f"crumb of {number}")
        await asyncio.sleep(0.01)
        mothtrap.capture_message(f"task {number}")

    async def main() -> None:
        mothtrap.add_breadcrumb("parent crumb")
        await asyncio.gather(*(handle(number) for number in range(5)))
        mothtrap.capture_message("parent")

    asyncio.run(main())
    found = by_message(sdk)
    for number in range(5):
        event = found[f"task {number}"]
        assert event["user"] == {"id": number}
        assert crumbs(event) == ["parent crumb", f"crumb of {number}"]
    parent = found["parent"]
    assert "user" not in parent
    assert crumbs(parent) == ["parent crumb"]


def test_an_isolation_scope_in_a_task(sdk: mothtrap.MemoryTransport) -> None:
    async def request(number: int) -> None:
        with mothtrap.isolation_scope():
            mothtrap.set_tag("request", str(number))
            await asyncio.sleep(0.01)
            mothtrap.capture_message(f"request {number}")

    async def main() -> None:
        mothtrap.set_user({"id": "parent"})
        await asyncio.gather(request(1), request(2))

    asyncio.run(main())
    found = by_message(sdk)
    assert found["request 1"]["tags"] == {"request": "1"}
    assert "user" not in found["request 2"]


def test_new_scope_restores_the_scope() -> None:
    before = get_current_scope()
    with mothtrap.new_scope() as scope:
        assert get_current_scope() is scope
        assert writable_scope() is scope
    assert get_current_scope() is before


def test_writable_scope_copies_a_scope_of_another_thread() -> None:
    scope = writable_scope()
    scope.set_tag("main", "yes")
    copies: list[Scope] = []

    def work() -> None:
        from mothtrap.scope import _current

        _current.set(scope)
        copies.append(writable_scope())

    thread = threading.Thread(target=work)
    thread.start()
    thread.join()
    assert copies[0] is not scope
    assert copies[0].tags == {"main": "yes"}


def test_the_scope_methods() -> None:
    scope = Scope()
    scope.set_tag("a", 1)
    scope.remove_tag("a")
    scope.set_context("order", {"id": 1})
    scope.set_context("order", None)
    scope.set_fingerprint([])
    scope.add_breadcrumb({"timestamp": "2026-12-21T10:00:00.000Z"})
    scope.clear_breadcrumbs()
    assert scope.tags == {}
    assert scope.contexts == {}
    assert scope.fingerprint is None
    assert list(scope.breadcrumbs) == []
    scope.set_user({"id": 1})
    scope.clear()
    assert scope.user is None


@pytest.mark.parametrize("scope", [mothtrap.new_scope, mothtrap.isolation_scope])
def test_a_scope_that_ends_in_another_context_does_not_throw(
    sdk: mothtrap.MemoryTransport, scope: Any
) -> None:
    """A dependency of FastAPI with ``yield`` runs its two parts in two contexts."""

    def dependency() -> Iterator[None]:
        with scope():
            mothtrap.set_tag("part", "dependency")
            yield

    outer = get_current_scope()
    generator = dependency()
    contextvars.copy_context().run(next, generator)
    assert next(generator, "end") == "end"
    assert get_current_scope() is outer

    # The second context can also be a copy that starts inside the block.
    generator = dependency()
    first = contextvars.copy_context()
    first.run(next, generator)
    second = first.run(contextvars.copy_context)
    assert second.run(next, generator, "end") == "end"
    assert "part" not in second.run(get_current_scope).tags
    mothtrap.capture_message("after")
    assert "tags" not in only_event(sdk)


@dataclasses.dataclass(frozen=True)
class FrozenError(Exception):
    code: int = 1


@pytest.mark.parametrize(
    "block", [mothtrap.new_scope, mothtrap.isolation_scope, lambda: use_scope(Scope())]
)
def test_a_scope_never_changes_the_exception_of_the_block(block: Callable[[], Any]) -> None:
    """``contextlib.contextmanager`` sets the traceback, and a frozen dataclass refuses it."""
    before, seen = get_current_scope(), []

    def work() -> None:
        with block():
            seen.append(get_current_scope())
            raise FrozenError()

    with pytest.raises(FrozenError):
        work()
    assert seen[0] is not before
    assert get_current_scope() is before


def test_a_scope_can_decorate_a_function(sdk: mothtrap.MemoryTransport) -> None:
    @mothtrap.new_scope()
    def work(depth: int) -> dict[str, str]:
        mothtrap.set_tag("depth", str(depth))
        if depth:
            assert work(depth - 1) == {"depth": "0"}
        return dict(get_current_scope().tags)

    before = dict(get_current_scope().tags)
    assert work(1) == {"depth": "1"}
    assert get_current_scope().tags == before

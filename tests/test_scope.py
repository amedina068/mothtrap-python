"""Tests of the scopes: the data of one thread, task or request stays in it."""

from __future__ import annotations

import asyncio
import contextvars
import dataclasses
import gc
import sys
import threading
import weakref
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
        assert event["user"] == {"id": str(number)}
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
        assert event["user"] == {"id": str(number)}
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


# One block object that the app uses more than one time


@pytest.mark.parametrize("make", [mothtrap.new_scope, mothtrap.isolation_scope])
def test_one_block_inside_itself(sdk: mothtrap.MemoryTransport, make: Callable[[], Any]) -> None:
    before, block = get_current_scope(), make()
    for _ in range(2):
        with block as first:
            with block as second:
                assert second is not first
                with pytest.raises(FrozenError), block:
                    raise FrozenError()
                assert get_current_scope() is second
            assert get_current_scope() is first
        assert get_current_scope() is before


def test_one_block_in_threads_at_the_same_time(sdk: mothtrap.MemoryTransport) -> None:
    block, barrier = mothtrap.new_scope(), threading.Barrier(4)
    turns = [threading.Event() for _ in range(5)]
    faults: list[int] = []

    def work(number: int) -> None:
        before = writable_scope()
        with block as first:
            mothtrap.set_tag("thread", str(number))
            with block:
                barrier.wait(10)
                # The threads leave the block in the order in which they came.
                turns[number].wait(10)
            if get_current_scope() is not first or first.tags != {"thread": str(number)}:
                faults.append(number)
        if get_current_scope() is not before or before.tags:
            faults.append(number)
        turns[number + 1].set()

    threads = [threading.Thread(target=work, args=(number,)) for number in range(4)]
    turns[0].set()
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(20)
    assert turns[4].is_set()
    assert faults == []


def test_one_block_in_asyncio_tasks_at_the_same_time(sdk: mothtrap.MemoryTransport) -> None:
    block = mothtrap.isolation_scope()

    async def work(number: int, outer: Scope) -> None:
        with block as first:
            mothtrap.set_tag("task", str(number))
            await asyncio.sleep(0.01 * (number % 3))
            with block:
                await asyncio.sleep(0.01 * (number % 2))
            assert get_current_scope() is first
            assert first.tags == {"task": str(number)}
        assert get_current_scope() is outer

    async def main() -> None:
        # The tasks start inside the block, so each one also has a copy of this entry.
        before = get_current_scope()
        with block as outer:
            await asyncio.gather(*(work(number, outer) for number in range(12)))
            assert get_current_scope() is outer
        assert get_current_scope() is before

    asyncio.run(main())


@pytest.mark.parametrize("last", ["first", "second"])
def test_one_block_with_one_scope_in_two_threads(last: str) -> None:
    """The scope is the same object, so it cannot tell which thread ends the block."""
    block, both, gone = use_scope(Scope()), threading.Barrier(2), threading.Event()
    restored: dict[str, bool] = {}

    def work(name: str) -> None:
        with use_scope(Scope()) as own:
            with block:
                both.wait(10)
                if name == last:
                    gone.wait(10)
            restored[name] = get_current_scope() is own
        if name != last:
            gone.set()

    threads = [threading.Thread(target=work, args=(name,)) for name in ("first", "second")]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(20)
    assert restored == {"first": True, "second": True}


@pytest.mark.parametrize("make", [mothtrap.new_scope, lambda: use_scope(Scope())])
def test_one_block_in_two_tasks_where_the_first_ends_last(make: Callable[[], Any]) -> None:
    block, order = make(), []

    async def work(name: str, wait: asyncio.Event, done: asyncio.Event) -> None:
        with use_scope(Scope()) as own:
            with block:
                await wait.wait()
            assert get_current_scope() is own
        order.append(name)
        done.set()

    async def main() -> None:
        started, second_ended = asyncio.Event(), asyncio.Event()
        first = asyncio.create_task(work("first", second_ended, asyncio.Event()))
        second = asyncio.create_task(work("second", started, second_ended))
        await asyncio.sleep(0)
        started.set()
        await asyncio.gather(first, second)

    asyncio.run(main())
    assert order == ["second", "first"]


def test_one_block_that_ends_in_another_context(sdk: mothtrap.MemoryTransport) -> None:
    block = mothtrap.new_scope()

    def steps() -> Iterator[None]:
        with block:
            yield

    # The two generators start and end in contexts of their own, as FastAPI does it for a
    # dependency with ``yield``.
    with block as outer:
        first, second = steps(), steps()
        for step in (first, second, first, second):
            contextvars.copy_context().run(next, step, None)
        assert get_current_scope() is outer

        # Here the context at the end has a copy of the scope of the block.
        third, inside = steps(), contextvars.copy_context()
        inside.run(next, third)
        later = inside.copy()
        later.run(next, third, None)
        assert later.run(get_current_scope) is outer


def test_an_entry_goes_away_with_its_block() -> None:
    """A thread starts the block, and another one ends it."""

    def steps() -> Iterator[None]:
        with mothtrap.new_scope() as scope:
            scopes.add(scope)
            yield

    scopes: weakref.WeakSet[Scope] = weakref.WeakSet()
    with ThreadPoolExecutor(max_workers=1) as pool:
        for _ in range(20):
            step = steps()
            pool.submit(next, step).result()
            next(step, None)
        del step
        gc.collect()
        assert len(scopes) <= 3


@pytest.mark.skipif(sys.version_info >= (3, 12), reason="the collector is safe there")
def test_a_block_changes_nothing_in_a_collection(sdk: mothtrap.MemoryTransport) -> None:
    """There, a set of a context variable can crash the interpreter."""
    block, seen = mothtrap.new_scope(), []

    class Closes:
        def __del__(self) -> None:
            with block:
                seen.append(get_current_scope())
            seen.append(get_current_scope())

    with block as scope:
        item: Any = Closes()
        item.own = item
        del item
        gc.collect()
        assert seen == [scope, scope]
        assert get_current_scope() is scope


def test_bind_scope_gives_the_scope_to_a_thread(sdk: mothtrap.MemoryTransport) -> None:
    def work(name: str, *, fail: bool = False) -> str:
        """The text of work."""
        before = dict(mothtrap.get_current_scope().tags)
        mothtrap.set_tag("work", name)
        mothtrap.capture_message(name)
        if fail:
            raise ValueError(name)
        return f"{name} {before}"

    with mothtrap.isolation_scope():
        mothtrap.set_user({"id": 1})
        mothtrap.set_tag("request", "one")
        bound = mothtrap.bind_scope(work)
        mothtrap.set_tag("later", "yes")
    assert (bound.__name__, bound.__doc__) == ("work", "The text of work.")
    with ThreadPoolExecutor(1) as pool:
        assert pool.submit(bound, "a").result() == "a {'request': 'one'}"
        with pytest.raises(ValueError, match="b"):
            pool.submit(bound, "b", fail=True).result()
        # The next job of the same thread has none of the data.
        assert pool.submit(work, "c").result() == "c {}"
    first, second, third = events(sdk)
    assert first["tags"] == {"request": "one", "work": "a"}
    assert second["tags"] == {"request": "one", "work": "b"}
    assert first["user"] == second["user"] == {"id": "1"}
    assert third["tags"] == {"work": "c"}
    assert "user" not in third


def test_an_uncaught_exception_of_a_thread_has_the_scope_of_bind_scope(
    memory: mothtrap.MemoryTransport, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(threading, "excepthook", lambda _: None)
    mothtrap.init(transport=memory)

    def work() -> None:
        mothtrap.set_tag("inner", "yes")
        raise ValueError("x")

    mothtrap.set_tag("order", "42")
    mothtrap.set_user({"id": 7})
    for target in (mothtrap.bind_scope(work), work):
        thread = threading.Thread(target=target)
        thread.start()
        thread.join()
    bound, plain = events(memory)
    assert bound["tags"] == {"order": "42", "inner": "yes"}
    assert bound["user"] == {"id": "7"}
    assert bound["exceptions"][0]["mechanism"] == {"type": "threading", "handled": False}
    # The scope of the first thread is not in another one.
    # Python 3.14 calls the hook outside the context of the thread.
    own = {} if sys.version_info >= (3, 14) else {"inner": "yes"}
    assert plain.get("tags", {}) == own
    assert "user" not in plain


def test_bind_scope_keeps_the_scope_of_the_caller(sdk: mothtrap.MemoryTransport) -> None:
    bound = mothtrap.bind_scope(lambda: mothtrap.set_tag("inner", "yes"))
    mothtrap.set_tag("outer", "yes")
    bound()
    assert mothtrap.get_current_scope().tags == {"outer": "yes"}


def test_each_run_of_a_bound_function_has_its_own_copy(sdk: mothtrap.MemoryTransport) -> None:
    def work(name: str) -> dict[str, str]:
        before = dict(get_current_scope().tags)
        mothtrap.set_tag(name, "yes")
        return before

    mothtrap.set_tag("order", "7")
    bound = mothtrap.bind_scope(work)
    with ThreadPoolExecutor(1) as pool:
        assert pool.submit(bound, "a").result() == {"order": "7"}
        assert pool.submit(bound, "b").result() == {"order": "7"}

"""The scope: the data that the app attaches to the next events.

Each thread, asyncio task and request has its own current scope in a
``contextvars.ContextVar``. A change to the scope goes to the scope of the
current context only:

- The thread or the task that made a scope changes it in place.
- Another thread or task that sees the same scope (for example a child task
  that copied the context of its parent) gets a copy first. Thus the user and
  the breadcrumbs of one task do not leak into its parent or its siblings.

The user has one exception. In an ASGI request, a child task or a thread can set the user,
for example a dependency of FastAPI behind an HTTP middleware. The task of the request then
finds this user in its ``SharedUser``. ``new_scope()`` never writes to it.

The global scope applies to all events of the process, in all threads.
"""

from __future__ import annotations

import functools
import itertools
import sys
import threading
import uuid
import weakref
from collections import deque
from collections.abc import Callable, Mapping
from contextlib import ContextDecorator
from contextvars import ContextVar
from typing import TYPE_CHECKING, Any, ParamSpec, TypeVar

from mothtrap._collector import is_collecting

if TYPE_CHECKING:
    from mothtrap._request import RequestInfo

MAX_BREADCRUMBS = 100

P = ParamSpec("P")
T = TypeVar("T")

RequestFactory = Callable[[], "RequestInfo | None"]
TransactionFactory = Callable[[], str | None]

# The order of the isolation scopes and of the captured exceptions. With it, the
# client knows if a request started after an exception object was captured.
sequence = itertools.count(1)


def _owner() -> tuple[int, weakref.ref[Any] | None]:
    """The current thread and the current asyncio task, if one runs."""
    task_ref: weakref.ref[Any] | None = None
    asyncio = sys.modules.get("asyncio")
    if asyncio is not None:
        try:
            task = asyncio.current_task()
        except RuntimeError:
            task = None
        if task is not None:
            task_ref = weakref.ref(task)
    return threading.get_ident(), task_ref


def _is_running(thread: int | None, owner: weakref.ref[Any] | None) -> bool:
    """True in the thread and in the asyncio task that ``_owner()`` told."""
    now, task = _owner()
    if now != thread:
        return False
    if task is None or owner is None:
        return task is None and owner is None
    return task() is owner()


class RequestMark:
    """Tells if a request is over. All the copies of the scope of the request have it.

    A task or a thread that the request started can still run, for example the consumer of a
    queue. Its events then have no data that the SDK reads from this request.
    """

    is_over = False


class SharedUser:
    """The users that the tasks and the threads of one ASGI request gave.

    Each writer has its own entry, so no writer can hide the user of another one. When two
    writers disagree, no event gets a user from here. Only the task that runs the request
    reads it, so a task never gets the user of the task next to it. An operation on the dict
    is atomic, so a lock is not necessary.
    """

    MAX_WRITERS = 64

    def __init__(self) -> None:
        self._entries: dict[object, tuple[int, dict[str, Any] | None]] = {}
        self._is_mixed = False
        self._is_closed = False
        self._thread, self._task = _owner()

    def write(self, writer: object, user: dict[str, Any] | None) -> None:
        if self._is_closed or self._is_mixed:
            return
        self._entries[writer] = (next(sequence), user)
        if len(self._entries) > self.MAX_WRITERS:
            # A long connection can have one task for each message.
            user_id = _plain_id(user)
            entries = list(self._entries.items())
            for other, (_, value) in entries:
                if other is not writer and user_id is not None and _plain_id(value) == user_id:
                    self._entries.pop(other, None)
            if len(self._entries) > self.MAX_WRITERS:
                self._is_mixed = True
                self._entries.clear()

    def read(self) -> tuple[dict[str, Any] | None, bool]:
        """The user, and True when the event must have no user from another place."""
        if not _is_running(self._thread, self._task):
            return None, False
        entries = list(self._entries.values())
        if self._is_closed or not (entries or self._is_mixed):
            return None, False
        if self._is_mixed:
            return None, True
        _, user = max(entries, key=lambda entry: entry[0])
        ids = {_plain_id(value) for _, value in entries}
        if user is None or (len(entries) > 1 and (len(ids) > 1 or None in ids)):
            return None, True
        return user, False

    def close(self) -> None:
        """The request ended. A task that still runs must not read or change its user."""
        self._is_closed = True
        self._entries.clear()


def _plain_id(user: dict[str, Any] | None) -> str | None:
    """The id as a string. The text of another object can start code of the app."""
    value = user.get("id") if user is not None else None
    return str(value) if type(value) in (str, int, uuid.UUID) else None


class Scope:
    """The user, tags, contexts, extra, fingerprint, level, transaction and
    breadcrumbs of the next events."""

    def __init__(self) -> None:
        # The user that the app gave. The user that the SDK finds is in ``RequestInfo.user``.
        self.user: dict[str, Any] | None = None
        # True after ``set_user(None)``. Then the event has no user from the global scope or
        # from the request.
        self.user_removed = False
        self.tags: dict[str, str] = {}
        self.contexts: dict[str, dict[str, Any]] = {}
        self.extra: dict[str, Any] = {}
        self.fingerprint: list[str] | None = None
        self.level: str | None = None
        self.transaction: str | None = None
        self.breadcrumbs: deque[dict[str, Any]] = deque(maxlen=MAX_BREADCRUMBS)
        self.request_factory: RequestFactory | None = None
        self.transaction_factory: TransactionFactory | None = None
        self.request_mark: RequestMark | None = None
        # The place in ``sequence`` of the isolation scope that this scope comes from.
        self.started = 0
        # The users of the tasks of one request, and this writer. A writer of None only reads.
        self._shared: SharedUser | None = None
        self._writer: object | None = None
        self._thread: int | None = None
        self._task: weakref.ref[Any] | None = None

    def copy(self) -> Scope:
        scope = Scope()
        scope.user = dict(self.user) if self.user is not None else None
        scope.user_removed = self.user_removed
        scope.tags = dict(self.tags)
        scope.contexts = {name: dict(value) for name, value in list(self.contexts.items())}
        scope.extra = dict(self.extra)
        scope.fingerprint = list(self.fingerprint) if self.fingerprint is not None else None
        scope.level = self.level
        scope.transaction = self.transaction
        scope.breadcrumbs = deque(self.breadcrumbs, maxlen=MAX_BREADCRUMBS)
        scope.request_factory = self.request_factory
        scope.transaction_factory = self.transaction_factory
        scope.request_mark = self.request_mark
        scope.started = self.started
        scope._shared = self._shared
        return scope

    def start_request(self) -> RequestMark:
        """Internal. The integration sets ``is_over`` at the end of the request."""
        self.request_mark = RequestMark()
        return self.request_mark

    def is_request_over(self) -> bool:
        """Internal. True when the two factories have the data of a request that is over."""
        return self.request_mark is not None and self.request_mark.is_over

    def share_user(self) -> SharedUser:
        """Internal. Collects the users that the child tasks of this scope give."""
        self._shared = SharedUser()
        self._writer = object()
        return self._shared

    def find_shared_user(self) -> tuple[dict[str, Any] | None, bool]:
        """Internal. The user of the request, and True when an event must have no user."""
        return self._shared.read() if self._shared is not None else (None, False)

    def set_user(self, user: Mapping[str, Any] | None) -> None:
        """Sets the user. Give None to remove it.

        Each field that you give goes out, except the credentials. An object that is not a
        dict, for example a database record, gives only its id.
        """
        # If the read of the object fails, the user from before must not stay.
        self.user = None
        self.user_removed = user is None
        self._share(None)
        if user is not None:
            self.user = dict(user) if isinstance(user, Mapping) else {"id": _record_id(user)}
            self._share(self.user)

    def _share(self, user: dict[str, Any] | None) -> None:
        if self._shared is not None and self._writer is not None:
            self._shared.write(self._writer, user)

    def set_tag(self, key: str, value: object) -> None:
        if isinstance(value, bool):
            text = "true" if value else "false"
        else:
            text = str(value)
        self.tags[str(key)] = text

    def set_tags(self, tags: dict[str, object]) -> None:
        for key, value in tags.items():
            self.set_tag(key, value)

    def remove_tag(self, key: str) -> None:
        self.tags.pop(key, None)

    def set_context(self, name: str, context: dict[str, Any] | None) -> None:
        """Sets a context. A context must be a dict. Give None to remove it."""
        if context is None:
            self.contexts.pop(name, None)
        else:
            self.contexts[name] = dict(context)

    def set_extra(self, key: str, value: Any) -> None:
        self.extra[str(key)] = value

    def set_fingerprint(self, fingerprint: list[str] | None) -> None:
        """Sets the grouping override. "{{ default }}" means the default hash."""
        self.fingerprint = [str(part) for part in fingerprint] if fingerprint else None

    def set_level(self, level: str | None) -> None:
        self.level = level

    def set_transaction(self, transaction: str | None) -> None:
        self.transaction = transaction

    def set_request_factory(self, factory: RequestFactory | None) -> None:
        """Sets the function that reads the request data at capture time."""
        self.request_factory = factory

    def set_transaction_factory(self, factory: TransactionFactory | None) -> None:
        """Sets the function that finds the transaction at capture time.

        The SDK calls it only when ``transaction`` is not set.
        """
        self.transaction_factory = factory

    def add_breadcrumb(self, breadcrumb: dict[str, Any]) -> None:
        self.breadcrumbs.append(breadcrumb)

    def clear_breadcrumbs(self) -> None:
        self.breadcrumbs.clear()

    def clear(self) -> None:
        """Removes all data from the scope."""
        self.user = None
        self.user_removed = False
        self.tags = {}
        self.contexts = {}
        self.extra = {}
        self.fingerprint = None
        self.level = None
        self.transaction = None
        self.breadcrumbs = deque(maxlen=MAX_BREADCRUMBS)
        self.request_factory = None
        self.transaction_factory = None
        self.request_mark = None
        self._share(None)
        self._shared = None

    def _claim(self) -> Scope:
        self._thread, self._task = _owner()
        return self

    def _is_owned(self) -> bool:
        return _is_running(self._thread, self._task)


def _record_id(record: Any) -> Any:
    found = getattr(record, "id", None)
    if found is None:
        found = getattr(record, "pk", None)
    if found is None and hasattr(record, "keys") and hasattr(record, "__getitem__"):
        try:
            return record["id"]  # A row of a database, for example sqlite3.Row.
        except (LookupError, TypeError):
            return None
    return found


_current: ContextVar[Scope | None] = ContextVar("mothtrap_scope", default=None)
_global = Scope()


def get_global_scope() -> Scope:
    """The scope of the whole process. Its data goes into each event.

    Change it at startup, before the app starts its threads.
    """
    return _global


def store_scope(scope: Scope) -> Scope:
    """Makes the scope the current one, except when that can crash the interpreter.

    In a collection, only code such as a ``__del__`` runs. Its change is lost, for
    example the breadcrumb of its log line, when the context has no own scope.
    """
    if not is_collecting():
        _current.set(scope)
    return scope


def read_scope() -> Scope:
    """The current scope, or an empty one. It never sets the context variable."""
    return _current.get() or Scope()


def get_current_scope() -> Scope:
    """The scope of the current thread, task or request. Read it only.

    To change it, use the module functions (for example
    ``mothtrap.set_tag()``) or ``new_scope()``.
    """
    return _current.get() or store_scope(Scope()._claim())


def writable_scope() -> Scope:
    """The current scope, or a copy of it when another thread or task owns it."""
    scope = _current.get()
    if scope is None:
        return store_scope(Scope()._claim())
    if not scope._is_owned():
        child = scope.copy()._claim()
        # A copy of new_scope() or bind_scope() has no writer, so its child has none.
        child._writer = object() if scope._writer is not None else None
        return store_scope(child)
    return scope


class _Block(ContextDecorator):
    """Runs a block with a scope, and puts the old scope back at the end.

    It is not a ``contextlib.contextmanager``. That one sets ``__traceback__`` on the
    exception of the block, and a frozen dataclass refuses it. The app then gets a
    ``FrozenInstanceError`` in place of its own exception.
    """

    def __init__(self, make: Callable[[], Scope]) -> None:
        self._make = make

    def __enter__(self) -> Scope:
        scope = self._make()
        if not is_collecting():
            before = get_current_scope()
            # A block that ended in another context leaves its entry here.
            entries = [entry for entry in _entries.get() if entry[0]() is not None]
            _entries.set((*entries, (weakref.ref(self), before)))
            _current.set(scope)
        return scope

    def __exit__(self, *error: object) -> None:
        if is_collecting():
            return
        entries = _entries.get()
        for index in reversed(range(len(entries))):
            block, before = entries[index]
            if block() is self:
                _entries.set(entries[:index] + entries[index + 1 :])
                _current.set(before)
                return
        # The block ends in another context than it started in, and this context has no
        # copy of its scope. A dependency of FastAPI with ``yield`` does that, and an
        # async generator that another task closes.


# The blocks that started in this context, with the scope from before each one. They are
# not in the block object, because threads and tasks can use one object at the same time.
_entries: ContextVar[tuple[tuple[weakref.ref[_Block], Scope], ...]] = ContextVar(
    "mothtrap_blocks", default=()
)


def new_scope() -> _Block:
    """Runs the block with a copy of the current scope.

    The changes go away at the end of the block.
    """
    return _Block(lambda: get_current_scope().copy()._claim())


def use_scope(scope: Scope) -> _Block:
    """Runs the block with a scope that an integration made before.

    A WSGI response iterator uses it, because it runs after the request
    scope ended.
    """
    return _Block(lambda: scope)


def isolation_scope() -> _Block:
    """Runs the block with a new scope for one request, job or task.

    The new scope is a copy of the current scope with no breadcrumbs, no user
    and no request. The framework integrations use it for each request.
    """
    return _Block(lambda: isolated_copy(get_current_scope()))


def bind_scope(function: Callable[P, T]) -> Callable[P, T]:
    """Gives the current scope to a function that runs in another thread.

    A new thread starts with an empty scope. ``bind_scope()`` copies the scope when you
    call it. Each run of the function changes its own copy only. An asyncio task does not
    need it. An ``async def`` function and a generator cannot use it.
    """
    bound = read_scope().copy()
    # The app asked for the data of the request, also after its end.
    if not bound.is_request_over():
        bound.request_mark = None

    @functools.wraps(function)
    def run(*args: P.args, **kwargs: P.kwargs) -> T:
        scope = bound.copy()._claim()
        with use_scope(scope):
            return function(*args, **kwargs)

    return run


_RUN_CODE = getattr(bind_scope(repr), "__code__", None)


def bound_scope(error: BaseException) -> Scope | None:
    """Internal. The scope of the function of ``bind_scope()`` that raised the exception.

    Python tells about the exception of a thread after the function ended. The frames of
    the exception still have the scope, so no other place must keep it.
    """
    found: Scope | None = None
    trace = error.__traceback__
    while trace is not None:
        if trace.tb_frame.f_code is _RUN_CODE:
            found = trace.tb_frame.f_locals.get("scope")
        trace = trace.tb_next
    return found


def isolated_copy(scope: Scope) -> Scope:
    """A copy with no breadcrumbs, no user and no request, for a new unit of work."""
    scope = scope.copy()
    scope.breadcrumbs.clear()
    scope.user = None
    scope.user_removed = False
    scope.request_factory = None
    scope.transaction_factory = None
    scope.request_mark = None
    scope._shared = None
    scope.started = next(sequence)
    return scope._claim()

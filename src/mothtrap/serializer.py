"""Turns any Python value into a JSON-safe value with a budget.

PROTOCOL.md, section 9: the serializer stops at depth 5, at 1,024 characters
for each string, at 100 keys for each object, and at a total number of
values. It never walks more of the input than the budget allows, so a very
large object graph costs little memory.

The ``repr()`` of an object is code of the app, and it can be slow. Thus all
the ``repr()`` calls of one event share a time budget. When the budget is
over, the other objects become ``[Truncated]``.

The scrubber filters a value by the name of its key. Thus, when the name of a
key is not known, its value does not go into the event.
"""

from __future__ import annotations

import dataclasses
import datetime
import enum
import math
import re
import sys
import time
import uuid
from collections.abc import Callable, Iterator, Mapping
from contextlib import contextmanager
from typing import Any, TypeVar

from mothtrap import _logger
from mothtrap._marks import Marks

MAX_DEPTH = 5
MAX_STRING = 1024
MAX_KEYS = 100
MAX_NODES = 2500
TRUNCATED = "[Truncated]"
# The total time of the repr() and str() calls and of the reads of the mappings of one
# event, in seconds.
MAX_REPR_SECONDS = 0.1
# The str() of these keys is code of Python and it is fast, so it needs no budget.
_FAST_KEYS = (type(None), bool, int, float, uuid.UUID, datetime.datetime, datetime.date)


_PLAIN_TYPES = frozenset((type(None), bool, int, float, str, dict, list, tuple))
_END: Any = object()

T = TypeVar("T")


class _Budget:
    """The time that the repr() calls of one event used."""

    __slots__ = ("__weakref__", "seconds")

    def __init__(self) -> None:
        self.seconds = 0.0

    def call(self, convert: Callable[..., T], *args: Any) -> T | None:
        """Calls a function that runs code of the app. None when the budget is over."""
        if self.seconds >= MAX_REPR_SECONDS:
            return None
        started = time.monotonic()
        try:
            return convert(*args)
        finally:
            self.seconds += time.monotonic() - started


# A weak reference for each thread, for the reasons that _logger.Work gives.
_active: Marks[_Budget] = Marks()


@contextmanager
def repr_budget() -> Iterator[None]:
    """All the serialize() calls in the block share one time budget.

    A block in another block uses the budget of the outer one.
    """
    if _active.get() is not None:
        yield
        return
    budget = _Budget()
    old = _active.set(budget)
    try:
        yield
    finally:
        _active.restore(old)


def _budget() -> _Budget:
    """The budget of the current event, or a new one outside an event."""
    return _active.get() or _Budget()


def in_budget(convert: Callable[..., str], *args: Any) -> str:
    """Calls a function that runs code of the app, in the budget of the event."""
    found = _budget().call(convert, *args)
    return TRUNCATED if found is None else found


class CutText(str):
    """A text that the SDK cut. It keeps the next characters for the scrubber.

    A cut inside "https://user:password@host" hides the password from the rules, because
    they look for the "@". Thus the scrubber reads ``source`` and then cuts again.
    """

    source: str
    # True when ``source`` is the full text.
    is_full: bool
    # For a body: all the text after the cut. A word in it can tell about a secret before the cut.
    rest: str = ""


# The number of characters that the scrubber reads after a cut.
CUT_MARGIN = 1024


# The message of MaxRetriesExceededError of Celery has the arguments of the task.
_TASK_ARGUMENTS = re.compile(r"(Can't retry [^\[]{1,300}\[[^\]]{0,300}\]) args:.*", re.DOTALL)


def without_arguments(text: str) -> str:
    """The text with no arguments of a Celery task. The name and the id of the task stay."""
    return _TASK_ARGUMENTS.sub(r"\1", text) if "Can't retry " in text else text


def cut(text: str, max_length: int) -> str:
    """Cuts a string to a number of characters, with "..." at the end."""
    if len(text) <= max_length:
        return text
    if max_length <= 3:
        return text[:max_length]
    source, is_full = (text.source, text.is_full) if type(text) is CutText else (text, True)
    out = CutText(source[: max_length - 3] + "...")
    out.source = source[: max_length + CUT_MARGIN]
    out.is_full = is_full and len(out.source) == len(source)
    return out


def cut_body(text: str) -> str:
    """Cuts a body that is a text. The scrubber also looks at the text after the cut."""
    out = cut(text, MAX_STRING)
    if type(out) is CutText and type(text) is not CutText:
        out.rest = text[MAX_STRING - 3 :]
    return out


def type_name(value: object) -> str:
    return type_name_of(type(value))


def type_name_of(cls: type) -> str:
    module = getattr(cls, "__module__", "")
    name = getattr(cls, "__qualname__", cls.__name__)
    return name if module in ("builtins", "", None) else f"{module}.{name}"


def safe_repr(value: object, max_length: int = MAX_STRING) -> str:
    """The repr() of a value. A repr() that fails gives the type name."""
    try:
        return cut(without_arguments(repr(value)), max_length)
    except _logger.time_limits:
        raise
    except (Exception, SystemExit):
        return f"[{type_name(value)}]"


def safe_str(value: object, max_length: int = MAX_STRING) -> str:
    """The str() of a value. A str() that fails gives the type name."""
    try:
        return cut(without_arguments(str(value)), max_length)
    except _logger.time_limits:
        raise
    except (Exception, SystemExit):
        return f"[{type_name(value)}]"


def serialize(
    value: Any,
    max_depth: int = MAX_DEPTH,
    max_string: int = MAX_STRING,
    max_nodes: int = MAX_NODES,
) -> Any:
    """Serializes one value with a new budget."""
    return _Serializer(max_depth, max_string, max_nodes).value(value, 1)


class _Serializer:
    def __init__(self, max_depth: int, max_string: int, max_nodes: int) -> None:
        self.max_nodes = max_nodes
        self.max_depth = max_depth
        self.max_string = max_string
        self.nodes = 0
        self.path: set[int] = set()
        self.budget = _budget()

    def text(self, convert: Callable[..., str], value: Any, *args: Any) -> str:
        """Calls safe_repr() or safe_str(), when the time budget is not over."""
        found = self.budget.call(convert, value, *args)
        return TRUNCATED if found is None else found

    def value(self, value: Any, depth: int) -> Any:
        """The JSON value. A value that fails gives its type name, and the others stay."""
        try:
            return self._value(value, depth)
        except _logger.time_limits:
            raise
        except Exception:
            return f"[{type_name(value)}]"

    def _value(self, value: Any, depth: int) -> Any:
        self.nodes += 1
        if self.nodes > self.max_nodes:
            return TRUNCATED
        if type(value) not in _PLAIN_TYPES:
            # Before the first isinstance(), because it loads a lazy object of Django.
            value, name = _without_query(value)
            if name is not None:
                return name
        if value is None or isinstance(value, bool):
            return value
        if isinstance(value, int):
            # JSON has no limit, but the server reads 64-bit numbers.
            return value if -(2**63) <= value < 2**63 else cut(str(value), self.max_string)
        if isinstance(value, float):
            if math.isnan(value):
                return "NaN"
            if math.isinf(value):
                return "Infinity" if value > 0 else "-Infinity"
            return value
        if isinstance(value, str):
            return cut(value, self.max_string)
        if isinstance(value, (bytes, bytearray, memoryview)):
            return cut(safe_repr(bytes(value[: self.max_string + CUT_MARGIN])), self.max_string)
        if isinstance(value, enum.Enum):
            return self.value(value.value, depth)
        if isinstance(value, (datetime.datetime, datetime.date, datetime.time)):
            return value.isoformat()
        if isinstance(value, (uuid.UUID, datetime.timedelta)):
            return str(value)
        if isinstance(value, BaseException):
            return cut(f"{type_name(value)}: {self.text(safe_str, value)}", self.max_string)
        if _hides_key(value):
            return f"[{type_name(value)}]"
        if depth > self.max_depth:
            return TRUNCATED
        marker = id(value)
        if marker in self.path:
            return "[Recursion]"
        self.path.add(marker)
        try:
            return self._container(value, depth)
        finally:
            self.path.discard(marker)

    def _container(self, value: Any, depth: int) -> Any:
        if isinstance(value, Mapping):
            return self._mapping(value, depth)
        if isinstance(value, (list, tuple, set, frozenset)):
            return self._sequence(value, depth)
        if dataclasses.is_dataclass(value) and not isinstance(value, type):
            fields = {
                field.name: getattr(value, field.name, None) for field in dataclasses.fields(value)
            }
            return {"__class": type_name(value), **self._mapping(fields, depth)}
        return self.text(safe_repr, value, self.max_string)

    def _mapping(self, value: Mapping[Any, Any], depth: int) -> dict[str, Any]:
        out: dict[str, Any] = {}
        # The read of another mapping is code of the app, and it can be slow.
        read = next if isinstance(value, dict) else self._next
        try:
            total = len(value)
            items = iter(value.items())
            for count in range(MAX_KEYS + 1):
                pair = read(items, _END)
                if pair is _END:
                    break
                if pair is None:
                    out["..."] = TRUNCATED
                    break
                key, item = pair
                if count >= MAX_KEYS:
                    out["..."] = f"[{total - count} more keys]"
                    break
                name = key if isinstance(key, str) else self.key(key)
                if name is None:
                    out[TRUNCATED] = TRUNCATED
                else:
                    out[cut(name, 200)] = self.value(item, depth + 1)
        except _logger.time_limits:
            raise
        except Exception:
            out["..."] = TRUNCATED
        return out

    def _next(self, items: Iterator[Any], end: object) -> Any:
        """The next item, in the time budget. None when the budget is over."""
        return self.budget.call(next, items, end)

    def key(self, key: Any) -> str | None:
        """The name of a key that is not a string, or None when it is not known."""
        try:
            if type(key) in _FAST_KEYS:
                return str(key)
            if type(key) is bytes:
                # cut() keeps the end of the name for the scrubber.
                return repr(key[: 200 + CUT_MARGIN])
            key, name = _without_query(key)
            if name is not None:
                return name
            return self.budget.call(str, key)
        except _logger.time_limits:
            raise
        except (Exception, SystemExit):
            return None

    def _sequence(self, value: Any, depth: int) -> list[Any]:
        out: list[Any] = []
        try:
            total = len(value)
            for count, item in enumerate(value):
                if count >= MAX_KEYS:
                    out.append(f"[{total - count} more items]")
                    break
                out.append(self.value(item, depth + 1))
        except _logger.time_limits:
            raise
        except Exception:
            out.append(TRUNCATED)
        return out


def _without_query(value: Any) -> tuple[Any, str | None]:
    """The value, or a text for an object of Django that starts a database query.

    The ``repr()`` of a ``QuerySet`` does a query. The ``__str__()`` of a model does one
    when it reads a relation or a deferred field. A ``LazyObject``, for example
    ``request.user``, loads its object when the SDK reads its class. The database can
    be the cause of the error.
    """
    functional = sys.modules.get("django.utils.functional")
    if functional is not None and issubclass(type(value), functional.LazyObject):
        wrapped = value.__dict__.get("_wrapped", functional.empty)
        if wrapped is functional.empty:
            return value, f"[{type_name(value)}]"
        value = wrapped
    query = sys.modules.get("django.db.models.query")
    if query is not None and issubclass(type(value), query.QuerySet):
        return value, f"[{type(value).__name__} of {type_name_of(value.model)}]"
    base = sys.modules.get("django.db.models.base")
    if base is not None and issubclass(type(value), base.Model):
        # The primary key comes from the __dict__, because the read of a deferred field
        # does a query. A key of another type can be a secret, for example a token.
        key = value.__dict__.get(type(value)._meta.pk.attname)
        text = f" {cut(str(key), 128)}" if type(key) in (int, uuid.UUID) else ""
        return value, f"[{type_name(value)}{text}]"
    return value, None


def _hides_key(value: object) -> bool:
    """True for the objects of the SDK that hold the key."""
    module = getattr(type(value), "__module__", "") or ""
    return module.startswith("mothtrap") and type(value).__name__ in (
        "Client",
        "Options",
        "HttpTransport",
        "BackgroundWorker",
    )

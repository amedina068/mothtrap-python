"""Turns any Python value into a JSON-safe value with a budget.

PROTOCOL.md, section 9: the serializer stops at depth 5, at 1,024 characters
for each string, at 100 keys for each object, and at a total number of
values. It never walks more of the input than the budget allows, so a very
large object graph costs little memory.

The ``repr()`` of an object is code of the app, and it can be slow. Thus all
the ``repr()`` calls of one event share a time budget. When the budget is
over, the other objects become ``[Truncated]``.
"""

from __future__ import annotations

import dataclasses
import datetime
import enum
import math
import time
import uuid
from collections.abc import Callable, Iterator, Mapping
from contextlib import contextmanager
from contextvars import ContextVar
from typing import Any

MAX_DEPTH = 5
MAX_STRING = 1024
MAX_KEYS = 100
MAX_NODES = 2500
TRUNCATED = "[Truncated]"
# The total time of the repr() and str() calls of one event, in seconds.
MAX_REPR_SECONDS = 0.1

# The time that the repr() calls of the current event used. It has one number.
_repr_time: ContextVar[list[float] | None] = ContextVar("mothtrap_repr_time", default=None)


@contextmanager
def repr_budget() -> Iterator[None]:
    """All the serialize() calls in the block share one time budget."""
    token = _repr_time.set([0.0])
    try:
        yield
    finally:
        _repr_time.reset(token)


def cut(text: str, max_length: int) -> str:
    """Cuts a string to a number of characters, with "..." at the end."""
    if len(text) <= max_length:
        return text
    if max_length <= 3:
        return text[:max_length]
    return text[: max_length - 3] + "..."


def type_name(value: object) -> str:
    cls = type(value)
    module = getattr(cls, "__module__", "")
    name = getattr(cls, "__qualname__", cls.__name__)
    return name if module in ("builtins", "", None) else f"{module}.{name}"


def safe_repr(value: object, max_length: int = MAX_STRING) -> str:
    """The repr() of a value. A repr() that fails gives the type name."""
    try:
        return cut(repr(value), max_length)
    except (Exception, SystemExit):
        return f"[{type_name(value)}]"


def safe_str(value: object, max_length: int = MAX_STRING) -> str:
    """The str() of a value. A str() that fails gives the type name."""
    try:
        return cut(str(value), max_length)
    except (Exception, SystemExit):
        return f"[{type_name(value)}]"


def serialize(value: Any, max_depth: int = MAX_DEPTH, max_string: int = MAX_STRING) -> Any:
    """Serializes one value with a new budget."""
    return _Serializer(max_depth=max_depth, max_string=max_string).value(value, 1)


class _Serializer:
    def __init__(self, max_depth: int, max_string: int) -> None:
        self.max_depth = max_depth
        self.max_string = max_string
        self.nodes = 0
        self.path: set[int] = set()
        self.repr_time = _repr_time.get() or [0.0]

    def text(self, convert: Callable[..., str], value: Any, *args: Any) -> str:
        """Calls safe_repr() or safe_str(), when the time budget is not over."""
        if self.repr_time[0] >= MAX_REPR_SECONDS:
            return TRUNCATED
        started = time.monotonic()
        try:
            return convert(value, *args)
        finally:
            self.repr_time[0] += time.monotonic() - started

    def value(self, value: Any, depth: int) -> Any:
        self.nodes += 1
        if self.nodes > MAX_NODES:
            return TRUNCATED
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
            return cut(safe_repr(bytes(value[: self.max_string])), self.max_string)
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
        try:
            total = len(value)
            for count, (key, item) in enumerate(value.items()):
                if count >= MAX_KEYS:
                    out["..."] = f"[{total - count} more keys]"
                    break
                name = key if isinstance(key, str) else self.text(safe_str, key)
                out[cut(name, 200)] = self.value(item, depth + 1)
        except Exception:
            out["..."] = TRUNCATED
        return out

    def _sequence(self, value: Any, depth: int) -> list[Any]:
        out: list[Any] = []
        try:
            total = len(value)
            for count, item in enumerate(value):
                if count >= MAX_KEYS:
                    out.append(f"[{total - count} more items]")
                    break
                out.append(self.value(item, depth + 1))
        except Exception:
            out.append(TRUNCATED)
        return out


def _hides_key(value: object) -> bool:
    """True for the objects of the SDK that hold the key."""
    module = getattr(type(value), "__module__", "") or ""
    return module.startswith("mothtrap") and type(value).__name__ in (
        "Client",
        "Options",
        "HttpTransport",
        "BackgroundWorker",
    )

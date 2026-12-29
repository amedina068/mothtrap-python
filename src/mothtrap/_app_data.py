"""Reads the data that the app puts on an exception, a log record or a user.

No read runs code of the app: a property can start a query or raise an error. Thus the
values come from the ``__dict__`` of an object and from the ``__dict__`` of its classes.
"""

from __future__ import annotations

import functools
import ipaddress
import itertools
import logging
import re
import types
import unicodedata
from collections.abc import Iterable, Mapping
from typing import Any

from mothtrap._scrub.keys import split
from mothtrap.serializer import MAX_KEYS, safe_str, serialize

# The mark on a captured exception object.
CAPTURED_MARKER = "__mothtrap_captured__"

# The fields of an exception that go out by default.
SAFE_FIELDS = (
    "code",
    "errno",
    "syscall",
    "status",
    "statusCode",
    "status_code",
    "sqlstate",
    "pgcode",
)
MAX_SAFE_STRING = 64

# These fields hold a client, a password or a request. They never go out.
# "history" has the responses before a redirect, and "args" the arguments of a task.
_BLOCKED_WORDS = frozenset(
    (
        *("config", "request", "req", "response", "resp", "header", "headers"),
        *("body", "content", "doc", "history", "args", "kwargs"),
    )
)
# A plain value with one of these ends goes out, for example "request_id".
_PLAIN_ENDS = ("id", "status", "time", "count", "size", "method")

# A field of a class with __slots__ and a field of a class of C, for example OSError.errno.
_MEMBERS = (types.MemberDescriptorType, types.GetSetDescriptorType)

_RECORD_FIELDS = frozenset(vars(logging.LogRecord("", 0, "", 0, "", (), None))) | {
    "message",
    "asctime",
    "taskName",
    # The text of the message with the colors of a terminal, from uvicorn.
    "color_message",
}

# The fields of the user in the protocol that are a text, with their maximum length.
USER_LIMITS = {"email": 256, "username": 128, "name": 256, "ip_address": 45}
_ADDRESSES = (ipaddress.IPv4Address, ipaddress.IPv6Address)

_NO_WORD = re.compile(r"[^a-z0-9]+")
# "IDs" is the word "id".
_PLURAL = re.compile(r"(?<=[A-Z]{2})s(?![a-z])")


def attributes(error: BaseException) -> dict[str, Any]:
    """The ``__dict__`` of an exception, with no code of its class.

    ``getattr()`` calls a ``__getattr__`` of the app, which can raise or have a value for
    each name. ``setattr()`` fails for a frozen dataclass.
    """
    found: dict[str, Any] = object.__getattribute__(error, "__dict__")
    return found


def exception_fields(error: BaseException, send_all: bool = False) -> dict[str, Any]:
    """The safe fields of an exception, or with ``send_all`` also its own fields."""
    own = attributes(error)
    found: dict[str, Any] = {}
    for name in SAFE_FIELDS:
        value = _safe_value(own[name] if name in own else _class_value(error, name))
        if value is not None:
            found[name] = value
    if send_all:
        for name, value in _limited(own.items()):
            if isinstance(name, str) and not name.startswith("_") and not _is_blocked(name, value):
                found[name] = value
    return found


def _is_blocked(name: str, value: Any) -> bool:
    words = _words(name).split("_")
    if _BLOCKED_WORDS.isdisjoint(words):
        return False
    return len(words) == 1 or words[-1] not in _PLAIN_ENDS or _safe_value(value) is None


def _class_value(error: BaseException, name: str) -> Any:
    for cls in type.__getattribute__(type(error), "__mro__"):
        members = type.__getattribute__(cls, "__dict__")
        if name not in members:
            continue
        value = members[name]
        if type(value) not in _MEMBERS:
            return value
        try:
            return value.__get__(error, type(error))
        except AttributeError:
            return None  # A slot with no value.
    return None


def _safe_value(value: Any) -> str | int | float | bool | None:
    """A short plain value, or None. The methods of a subclass do not run."""
    kind = type(value)
    if kind is bool:
        return bool(value)
    if issubclass(kind, int):
        number = int.__index__(value)
        return number if -(2**63) <= number < 2**63 else None
    if issubclass(kind, float):
        return float.__float__(value)
    if issubclass(kind, str) and 0 < str.__len__(value) <= MAX_SAFE_STRING:
        return str.__str__(value)
    return None


def exception_notes(errors: Iterable[BaseException]) -> list[str]:
    """The ``__notes__`` of the exceptions. A linked exception gives its type also."""
    out: list[str] = []
    for index, error in enumerate(errors):
        notes: Any = attributes(error).get("__notes__")
        if type(notes) not in (list, tuple):
            continue
        prefix = f"{type(error).__name__}: " if index else ""
        for note in notes[: MAX_KEYS - len(out)]:
            if isinstance(note, str):
                out.append(prefix + note)
    return out


def record_extra(record: logging.LogRecord) -> dict[str, Any]:
    """The values that the app gave in ``extra=`` of a log call."""
    # Django puts the request in the record. Its text has the URL with the query.
    is_django = record.name.split(".", 1)[0] == "django"
    args = record.args
    return dict(
        _limited(
            (name, value)
            for name, value in vars(record).items()
            if name not in _RECORD_FIELDS
            and not name.startswith("_")
            # Celery gives the arguments of the message also as an extra value.
            and not (args and value is args)
            and not (is_django and name == "request")
        )
    )


def user_text(value: Any) -> str | None:
    """The value of a user field of the protocol as text, or None for another type."""
    # Not isinstance(): it loads a lazy object of Django, and that starts a query.
    kind = type(value)
    if issubclass(kind, str):
        return str.__str__(value)
    if kind in (int, float, *_ADDRESSES):
        return safe_str(value, 256)
    return None


def own_user_fields(user: Mapping[Any, Any]) -> dict[Any, Any]:
    """The fields of the user that the protocol does not know, for ``user.data``.

    A field of the protocol with a value that is not a text, for example a dict in
    ``name``, is one of them.
    """
    others = (
        (key, value)
        for key, value in user.items()
        if key not in ("id", "data")
        and not (key in USER_LIMITS and (value is None or user_text(value) is not None))
    )
    moved: dict[Any, Any] = serialize(dict(_limited(others)), max_depth=3, max_nodes=500)
    return moved


@functools.lru_cache(maxsize=512)
def _words(key: str) -> str:
    plain = unicodedata.normalize("NFKD", key.replace("IPv", "Ipv"))
    letters = "".join(char for char in plain if not unicodedata.combining(char))
    return _NO_WORD.sub("_", split(_PLURAL.sub("", letters))).strip("_")


def _limited(items: Iterable[tuple[Any, Any]]) -> Iterable[tuple[Any, Any]]:
    """The first items. The serializer keeps no more of them."""
    return itertools.islice(items, MAX_KEYS)

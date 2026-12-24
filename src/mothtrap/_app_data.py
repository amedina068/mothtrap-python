"""Reads the data that the app puts on an exception, a log record or a user.

No read runs code of the app: a property can start a query or raise an error. Thus the
values come from the ``__dict__`` of an object and from the ``__dict__`` of its classes.
"""

from __future__ import annotations

import functools
import itertools
import logging
import re
import types
import unicodedata
from collections.abc import Iterable, Mapping
from typing import Any

from mothtrap.scrubber import FILTERED, split_key, squash_key
from mothtrap.serializer import MAX_KEYS, serialize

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

# The rules read the words of a key with "_" between them, for example "last_login_ip". A
# key can also have no separator, for example "phonenumber". Then "_?" in a rule finds the
# word. The words are in English and in Spanish.
#
# A usual end after a private word, for example "phone_verified" and "email_count".
_NOT_PRIVATE = (
    r"(?!(?:.*_)?(?:ids?|count|type|status|verified|confirmed|enabled|subscribed|provider"
    r"|domain|frequency|app|os|version|[a-z]+_at)$)"
)
# A name alone. Under one of the parents below, it is not the name of a person: the name in
# "current_team" stays, and the name in "team_owner" does not.
_LONE_NAME = re.compile(r"(?:(?:user_?)?(?:names?|login)|nombres?)_?\d*\Z")
_NO_PERSON = re.compile(
    r"(?:\A|_)(?:team|plan|company|companie|organi[sz]ation|tenant|role|group|project|store|shop)"
    r"s?\Z"
)
_NAME_PART = r"(?:first|middle|last|full|given|family)"
_PERSON_NAME = re.compile(
    rf"(?:\A|_)(?:(?:{_NAME_PART}|[fl]|display|maiden|legal|preferred|real|screen|nick|user|sur"
    rf"|fore)_?names?|names?_?{_NAME_PART}|nombres?_?completos?"
    r"|apellidos?(?:_?(?:paterno|materno))?)\d*(?:_|\Z)"
    r"|(?:\A|_)nombres?\d*_|_nombres?\d*\Z"
)
_EMAIL = re.compile(
    r"(?:\A|_)(?:(?:user|work|home|personal|contact|billing)_?)?"
    r"(?:e_?mails?|mails?|correos?(?:_?electronicos?)?)(?:_?address(?:es)?)?\d*(?:_|\Z)"
    + _NOT_PRIVATE
)
_IP = re.compile(
    r"(?:\A|_)(?:(?:last_?)?(?:login|sign_?in|client|remote|user)?_?ips?\d*|ip_?v[46]"
    r"|(?:client|remote|user)?_?ip_?addr(?:ess(?:es)?)?|remote_?addr(?:ess)?)(?:_|\Z)"
)
_CONTACT = re.compile(
    r"(?:\A|_)(?:(?:(?:tele|cell|mobile|home|work|contact|user)_?)?phones?(?:_?numbers?)?"
    r"|mobiles?(?:_?numbers?)?|cell|tel|whatsapp"
    r"|(?:(?:home|work|street|billing|shipping|postal|mailing|user)_?)?address(?:es)?|streets?"
    r"|birth|birth_?da(?:y|te)s?|date_?of_?birth|dob"
    r"|(?:numero_?(?:de_?)?)?(?:telefonos?|celular(?:es)?|movil(?:es)?)(?:_?fijos?)?"
    r"|direccion(?:es)?|domicilios?|calles?|(?:fecha_?(?:de_?)?)?nacimiento|cumpleanos)"
    r"\d*(?:_|\Z)" + _NOT_PRIVATE
)
# The names that the protocol knows, also in a ``user.data`` that the app wrote.
_OWN_NAMES = {
    "email": "send_user_email",
    "name": "send_user_name",
    "username": "send_user_name",
    "ip": "send_user_ip",
    "ipaddress": "send_user_ip",
}
_NO_WORD = re.compile(r"[^a-z0-9]+")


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


def custom_user_fields(
    user: Mapping[Any, Any], known: Mapping[str, str], options: Any
) -> tuple[dict[Any, Any], set[str]]:
    """The fields of the user that the protocol does not know, for ``user.data``.

    An email address, a name and an IP address need their options there too. A phone number,
    an address and a birth date become ``[Filtered]``. The second value has the options that
    removed a field, also a field that the protocol knows.
    """
    names = {name: option for name, option in known.items() if name in user}
    removed = {
        option
        for name, option in names.items()
        if option and isinstance(user[name], str) and not getattr(options, option)
    }
    moved = serialize(
        dict(_limited((key, value) for key, value in user.items() if key not in names)),
        max_depth=3,
        max_nodes=500,
    )
    allowed = frozenset(squash_key(name) for name in options.scrub_allow)

    def clean(value: Any, parent: str = "") -> Any:
        if isinstance(value, list):
            return [clean(item, parent) for item in value]
        if not isinstance(value, dict):
            return value
        out: dict[str, Any] = {}
        for key, item in value.items():
            option = None if isinstance(item, bool) else _option_of(key, parent)
            if option == "scrub_allow":
                out[key] = item if squash_key(key) in allowed else FILTERED
            elif option is None:
                out[key] = clean(item, key)
            elif getattr(options, option):
                out[key] = item
            else:
                removed.add(option)
        return out

    found: dict[Any, Any] = clean(moved)
    return found, removed


def own_user_data(data: Mapping[Any, Any], options: Any) -> tuple[dict[Any, Any], set[str]]:
    """The ``user.data`` that the app wrote, and the options that removed a field of it.

    The app chose these fields. Thus only the names of the protocol obey their options.
    """
    removed = {
        key: option
        for key in data
        if isinstance(key, str)
        and (option := _OWN_NAMES.get(squash_key(key)))
        and not getattr(options, option)
    }
    return {key: data[key] for key in data if key not in removed}, set(removed.values())


def _option_of(key: str, parent: str) -> str | None:
    """The option that a private field of the user needs, or None for another field.

    ``parent`` is the key of the outer dict. A list gives its own key to its items.
    """
    words = _words(key)
    if is_email_key(key):
        return "send_user_email"
    if _IP.search(words):
        return "send_user_ip"
    if _PERSON_NAME.search(words) or (
        _LONE_NAME.match(words) and not _NO_PERSON.search(_words(parent))
    ):
        return "send_user_name"
    return "scrub_allow" if _CONTACT.search(words) else None


def is_email_key(key: str) -> bool:
    return _EMAIL.search(_words(key)) is not None


@functools.lru_cache(maxsize=512)
def _words(key: str) -> str:
    plain = unicodedata.normalize("NFKD", key.replace("IPv", "Ipv"))
    letters = "".join(char for char in plain if not unicodedata.combining(char))
    return _NO_WORD.sub("_", split_key(letters)).strip("_")


def _limited(items: Iterable[tuple[Any, Any]]) -> Iterable[tuple[Any, Any]]:
    """The first items. The serializer keeps no more of them."""
    return itertools.islice(items, MAX_KEYS)

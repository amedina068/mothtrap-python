"""Reads the data that the app puts on an exception, a log record or a user.

No read runs code of the app: a property can start a query or raise an error. Thus the
values come from the ``__dict__`` of an object and from the ``__dict__`` of its classes.
"""

from __future__ import annotations

import itertools
import logging
import re
import types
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
_BLOCKED_FIELDS = frozenset(("config", "request", "response", "headers"))

# A field of a class with __slots__ and a field of a class of C, for example OSError.errno.
_MEMBERS = (types.MemberDescriptorType, types.GetSetDescriptorType)

_RECORD_FIELDS = frozenset(vars(logging.LogRecord("", 0, "", 0, "", (), None))) | {
    "message",
    "asctime",
    "taskName",
    # The text of the message with the colors of a terminal, from uvicorn.
    "color_message",
}

# The names of a private field of the user, with no upper case, no "-" and no "_".
_PRIVATE_USER_FIELDS = {
    "send_user_email": "email emailaddress mail correo",
    "send_user_name": "name username userlogin login firstname middlename lastname fullname "
    "displayname givenname familyname surname nickname nombre apellido apellidos",
    "send_user_ip": "ipaddress ipaddr clientip remoteaddr remoteip",
}
_OPTION_OF = {
    name: option for option, names in _PRIVATE_USER_FIELDS.items() for name in names.split()
}
# A key with one of these words has a phone number, an address or a birth date.
_CONTACT_WORDS = frozenset(
    (
        *("phone", "mobile", "telephone", "cellphone", "cell", "tel", "address", "street"),
        *("birthday", "birthdate", "birth", "dob"),
        *("telefono", "celular", "direccion", "calle", "nacimiento"),
    )
)
_WORD = re.compile(r"[a-z]+")
_IP_WORD = re.compile(r"(?<![a-z0-9])(?:ip|ips|ipv4|ipv6|remote_addr)(?![a-z0-9])")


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
            if (
                isinstance(name, str)
                and not name.startswith("_")
                and name.lower() not in _BLOCKED_FIELDS
            ):
                found[name] = value
    return found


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

    def clean(value: Any) -> Any:
        if isinstance(value, list):
            return [clean(item) for item in value]
        if not isinstance(value, dict):
            return value
        out: dict[str, Any] = {}
        for key, item in value.items():
            name = squash_key(key)
            option = "send_user_ip" if _IP_WORD.search(_words(key)) else _OPTION_OF.get(name)
            if option is not None:
                if getattr(options, option):
                    out[key] = item
                else:
                    removed.add(option)
            elif options.scrub and name not in allowed and _is_contact(key):
                out[key] = FILTERED
            else:
                out[key] = clean(item)
        return out

    found: dict[Any, Any] = clean(moved)
    return found, removed


def _words(key: str) -> str:
    """The words of the key with "_" between them, for example "last_login_ip"."""
    return split_key(key.replace("IPv", "Ipv"))


def _is_contact(key: str) -> bool:
    return not _CONTACT_WORDS.isdisjoint(_WORD.findall(_words(key)))


def _limited(items: Iterable[tuple[Any, Any]]) -> Iterable[tuple[Any, Any]]:
    """The first items. The serializer keeps no more of them."""
    return itertools.islice(items, MAX_KEYS)

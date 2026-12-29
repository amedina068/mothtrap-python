"""The parameters of a route.

The transaction of an event is often the template of the route, for example
"POST /password/reset/{token}". So it tells the name of each part of the path.
"""

from __future__ import annotations

import enum
import re
from typing import TYPE_CHECKING

from mothtrap._scrub import facts, keys

if TYPE_CHECKING:
    from mothtrap._scrub.rules import Rules


class Part(enum.Enum):
    SECRET = 1
    # The name tells that a long random value is not a token.
    USUAL = 2


# The names of a value that is random but opens nothing: the hash of a file, or the name of a
# page.
_USUAL_NAMES = frozenset(
    (
        *("hash", "sha", "sha1", "sha256", "md5", "checksum", "digest", "etag", "commit"),
        *("revision", "slug", "filename"),
    )
)
# A method can be before the template, for example "GET /a".
_TEMPLATE = re.compile(r"[A-Z]*\s*(/.*)", re.DOTALL | re.ASCII).fullmatch
_NAME_END = re.compile("[:?}]")
_COLON_END = re.compile("[?(]")


def parts(transaction: str, path: str, rules: Rules) -> dict[int, Part]:
    """SECRET or USUAL for a part of the path, as split("/") gives the parts.

    It is empty when the transaction is not a template of the path. The app can be in a folder
    of the host, so the template is the end of the path.
    """
    match = _TEMPLATE(transaction)
    if match is None or not any(mark in match.group(1)[1:] for mark in "{:<"):
        return {}
    template = match.group(1).strip("/").split("/")
    values = path.rstrip("/").split("/")
    offset = len(values) - len(template)
    if offset < 0:
        return {}
    found: dict[int, Part] = {}
    before = ""
    for index, name in enumerate(template, offset):
        value = values[index]
        parameter = _parameter(name)
        if parameter is None:
            if name != value:
                return {}
            before = name
        elif rules.has_app_word(parameter) or facts.is_secret_part(
            parameter, before, value, rules.rule(parameter, before)
        ):
            found[index] = Part.SECRET
        elif keys.exact(parameter) in _USUAL_NAMES:
            found[index] = Part.USUAL
    return found


def _parameter(part: str) -> str | None:
    """The name of a parameter.

    It reads {token} and {path:path} of FastAPI and Starlette, <token> and <int:id> of Django
    and Flask, {token?} and {post:slug} of Laravel, and :token of Express.
    """
    if part.startswith("{") and part.endswith("}"):
        return _NAME_END.split(part[1:], maxsplit=1)[0]
    if part.startswith("<") and part.endswith(">"):
        return part[1:-1].rpartition(":")[2]
    return _COLON_END.split(part[1:], maxsplit=1)[0] if part.startswith(":") else None

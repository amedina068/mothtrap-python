"""The secret part of a webhook URL. A person who knows the URL can send messages.

For most services the path is the secret, and the host stays. For a Teams workflow and for
Google Chat, a parameter is the secret.
"""

from __future__ import annotations

import re

from mothtrap._scrub.source import FILTERED, Edits

_NO_CASE = re.IGNORECASE | re.ASCII

# One or more slashes. In JSON text, a "/" can have backslashes before it. In a query, it can
# be %2F.
_SLASH = r"(?:\\*/|%2F)+"
_HOST = r"(?:\b|%2F)"
_PORT = "(?::[0-9]+)?"

# The part of the URL that stays. The secret comes after it.
_START = re.compile(
    rf"{_HOST}hooks\.slack\.com{_PORT}{_SLASH}(?:services|workflows|triggers){_SLASH}"
    # The path of Slack with no host.
    rf"|/services{_SLASH}(?=T[A-Z0-9]{{7,}}{_SLASH}B[A-Z0-9]{{7,}}{_SLASH}[A-Z0-9]{{16}})"
    rf"|{_HOST}discord(?:app)?\.com{_PORT}{_SLASH}api{_SLASH}(?:v[0-9]+{_SLASH})?webhooks{_SLASH}"
    # The path of Discord with no host.
    rf"|/api{_SLASH}(?:v[0-9]+{_SLASH})?webhooks{_SLASH}"
    rf"(?=[0-9]{{15,20}}{_SLASH}[A-Z0-9_\-]{{30}})"
    rf"|{_HOST}hook\.(?:[a-z0-9\-]+\.){{0,5}}(?:make|integromat)\.com{_PORT}{_SLASH}"
    rf"|{_HOST}hooks\.zapier\.com{_PORT}{_SLASH}hooks{_SLASH}"
    rf"|{_HOST}api\.telegram\.org{_PORT}{_SLASH}(?:file{_SLASH})?bot(?P<telegram>)"
    rf"|\.webhook\.office\.com{_PORT}{_SLASH}"
    rf"|{_HOST}outlook\.office(?:365)?\.com{_PORT}{_SLASH}webhook{_SLASH}",
    _NO_CASE,
).search

# The rest of the secret path. A backslash is a part of it only before a "/".
_PATH = re.compile(r"""(?:[^\\"'`<>?#&,;()\[\]{}|\s\x00-\x1f\x7f]+|\\+(?=/))*""", re.ASCII).match
# The token of a Telegram bot. The method after it stays.
_TOKEN = re.compile(r"""(?:[^\\"'`<>?#&,;()\[\]{}|\s\x00-\x1f\x7f/%]+|%(?!2F))*""", _NO_CASE).match

# The URL of a webhook with its secret in the query, from its host to its end.
_QUERY = re.compile(
    r"(?:\.logic\.azure\.(?:com|us|cn)"
    r"|\.api\.(?:(?:gov|high)\.)?powerplatform\."
    r"(?:com|microsoft\.us|partner\.microsoftonline\.cn)"
    r"|\.api\.appsplatform\.us"
    r"""|(?:\b|%(?:25)*2F)chat\.googleapis\.com)\b[^\s"'`<>]*""",
    _NO_CASE,
)
_QUERY_HINTS = ("logic.azure", "appsplatform", "googleapis", "powerplatform")

# A secret parameter and its value. In JSON text, "&" and "=" can be \u0026 and \u003d. In the
# query of another URL, a character can be %26 or %2526.
_SECRET = re.compile(
    r"((?:[?&;]|\\u0026|%(?:25)*(?:26|3F))(?:sig|key|token)(?:=|\\u003d|%(?:25)*3D))"
    r"(?:[A-Z0-9_.~+/=*\-]+|\\u003d|\\/|%(?:25)*(?:2B|2D|2E|2F|3D|5F|7E))+",
    _NO_CASE,
)


def filter_webhooks(text: str) -> str:
    lower = text.lower()
    if "hook" in lower or "telegram.org" in lower or "/services" in lower:
        text = _filter_paths(text)
    if any(hint in lower for hint in _QUERY_HINTS):
        text = _QUERY.sub(lambda url: _SECRET.sub(rf"\1{FILTERED}", url.group()), text)
    return text


def _filter_paths(text: str) -> str:
    edits = Edits(text)
    index = 0
    while (found := _START(text, index)) is not None:
        start = found.end()
        path = (_PATH if found.group("telegram") is None else _TOKEN)(text, start)
        # A mark at the end is a part of the sentence.
        end = start + len(path.group().rstrip(".:!")) if path else start
        if end > start:
            edits.replace(start, end, FILTERED)
        index = end
    return edits.finish()

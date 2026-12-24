"""Removes secrets before the event leaves the app.

The key rules are the default PII rules of the Mothtrap server
(docs/event-model.md, "PII rules"), so the SDK and the server agree. The
rules are the same as the rules of mothtrap-php:

- The value of a sensitive key becomes [Filtered]. The key stays.
- A card number that passes the Luhn check becomes [Filtered].
- A sensitive query parameter in a URL becomes key=[Filtered].
- Value patterns in free text: an email address, a bearer token, a JSON Web
  Token, a Mothtrap key, a bcrypt or Argon2 hash, the password of a URL, and
  key=value with a sensitive key.
- The API keys of common services that have a fixed prefix. Only this SDK has
  this rule.
- A part of a URL path that looks like a token.

Each text rule takes a time that grows in proportion to the length of the
text. Python runs a regular expression with the global lock, so a slow rule
stops all the threads and the event loop of the app. A rule with a variable
part before its fixed part ("://" of a URL, "@" of an email address, ".eyJ" of
a JSON Web Token) looks for the fixed part first, and then reads back from it. Such a
rule, written as one regular expression, reads the same run of characters
again from each character.
"""

from __future__ import annotations

import functools
import json
import re
from collections.abc import Iterable
from typing import Any
from urllib.parse import unquote_plus

FILTERED = "[Filtered]"

# The words of the server. A key that contains one of them is sensitive.
DEFAULT_WORDS = (
    "password",
    "passwd",
    "pwd",
    "secret",
    "token",
    "api_key",
    "apikey",
    "access_key",
    "auth",
    "credentials",
    "cookie",
    "session",
    "csrf",
    "xsrf",
    "private_key",
    "client_secret",
    "credit_card",
    "card_number",
    "cvv",
    "ssn",
)

# More words of the SDK. A key that contains one of them is sensitive.
SDK_WORDS = ("signature", "jwt", "bearer", "sessid", "dsn")

# Short words. They match only a whole part of the key. The parts are split
# at "_", ".", "[" and "]". So "otp_code" matches and "footprint" does not.
PART_WORDS = frozenset(("sig", "otp", "pin", "sid"))

# Very common words. They match only the whole key or its last part after
# "." or "[". So "user[code]" matches and "status_code" does not.
KEY_WORDS = frozenset(("code", "key"))

_VALUE_PATTERNS: tuple[tuple[re.Pattern[str], str], ...] = (
    # A Mothtrap key: mts_ and mtp_, or rbs_ and rbp_ from before the rename.
    (re.compile(r"\b(?:mt|rb)[sp]_[0-9a-f]{32}\b"), FILTERED),
)

# The API keys of common services. Each form has a fixed prefix and a minimum length.
_API_KEY_MARKS = (
    "sk_",
    "rk_",
    "whsec_",
    "sk-",
    "gh",
    "github_pat_",
    "AKIA",
    "ASIA",
    "xox",
    "AIza",
    "glpat-",
)
_API_KEY = re.compile(
    r"\b(?:"
    r"(?:sk|rk)_(?:live|test)_[A-Za-z0-9]{16,}|whsec_[A-Za-z0-9+/=]{16,}"  # Stripe
    r"|sk-(?:ant|proj|svcacct|admin)-[A-Za-z0-9_\-]{20,}|sk-[A-Za-z0-9]{40,}"  # AI services
    r"|gh[oprsu]_[A-Za-z0-9]{36,}|github_pat_[A-Za-z0-9_]{22,}"  # GitHub
    r"|(?:AKIA|ASIA)[A-Z0-9]{16}\b"  # AWS
    r"|xox[abeoprs]-[A-Za-z0-9\-]{10,}"  # Slack
    r"|AIza[A-Za-z0-9_\-]{35}"  # Google
    r"|glpat-[A-Za-z0-9_\-]{20,}"  # GitLab
    r")"
)

# These rules run after the rule of the JSON Web Tokens. The order is important:
# a rule that hides a part of a token can stop the match of the next rule.
_LATER_PATTERNS: tuple[tuple[re.Pattern[str], str], ...] = (
    # A bearer token of 8 or more characters with a digit or a symbol.
    (
        re.compile(
            r"\b(bearer)\s+(?=[A-Za-z0-9._~+/=|\-]*[0-9._~+/=|\-])[A-Za-z0-9._~+/=|\-]{8,}",
            re.IGNORECASE,
        ),
        r"\1 " + FILTERED,
    ),
    # A bcrypt hash.
    (re.compile(r"\$2[abxy]?\$\d{2}\$[./A-Za-z0-9]{22,}"), FILTERED),
    # An Argon2 hash.
    (re.compile(r"\$argon2(?:id|i|d)\$[A-Za-z0-9=,$./+]+"), FILTERED),
)

# The password in the user info of a URL: scheme://user:password@host. The last
# four characters are letters for re.IGNORECASE, so a scheme can have them.
_SCHEME = (
    "abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789+.-\u0130\u0131\u017f\u212a"
)
_SCHEME_START = re.compile(r"\b[a-z]", re.IGNORECASE)
_USER_INFO = re.compile(r"(://[^\s/:@]*:)[^\s/@]+@")

_EMAIL_LOCAL = "abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789._%+-"
_EMAIL_DOMAIN = re.compile(r"@[A-Za-z0-9\-]+(?:\.[A-Za-z0-9\-]+)*\.[A-Za-z]{2,}")

# A JSON Web Token: two base64url parts that start with {" and a signature.
_JWT_PART = "abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789_-"
_JWT_START = re.compile(r"\beyJ[A-Za-z0-9_\-]")
_JWT_END = re.compile(r"\.eyJ[A-Za-z0-9_\-]+\.[A-Za-z0-9_\-]*")

# key=value with no space, key = 'value' with a quoted value, and
# "key": value with a quoted key.
_KEY_VALUE = re.compile(
    r"""(?<![A-Za-z0-9_.\-\[\]])(["']?)([A-Za-z_][A-Za-z0-9_.\-\[\]]*)\1"""
    r"""(?:(\s*[=:]\s*)("(?:[^"\\]|\\.)*"|'(?:[^'\\]|\\.)*')|(=)([^\s&,;'"()<>{}\[\]]+))"""
)

_CARD = re.compile(r"[0-9](?:[ -]?[0-9]){12,18}")
_UUID = re.compile(r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$", re.IGNORECASE)
_TOKEN_PART = re.compile(r"^[A-Za-z0-9_\-]+$")
_SCHEME_HOST = re.compile(r"^[a-z][a-z0-9+.\-]*://[^/]*", re.IGNORECASE)
_KEY_PARTS = re.compile(r"[_.\[\]]+")
_LAST_PARTS = re.compile(r"[.\[\]]+")


def normalize_key(key: str) -> str:
    return key.lower().replace("-", "_").replace(" ", "_")


class Scrubber:
    """Applies the key rules and the text rules of the module docstring."""

    def __init__(self, extra_words: Iterable[str] = ()) -> None:
        extra = (normalize_key(word) for word in extra_words if word)
        self._words = tuple(dict.fromkeys([*DEFAULT_WORDS, *SDK_WORDS, *extra]))
        # The frames of one app have the same source lines in many events.
        self.scrub_line = functools.lru_cache(maxsize=4096)(self.scrub_text)

    def is_sensitive(self, key: str) -> bool:
        normal = normalize_key(key)
        if any(word in normal for word in self._words):
            return True
        parts = [part for part in _KEY_PARTS.split(normal) if part]
        if not parts:
            return False
        if PART_WORDS.intersection(parts):
            return True
        last = [part for part in _LAST_PARTS.split(normal) if part]
        return bool(last) and last[-1] in KEY_WORDS

    def scrub(self, value: Any) -> Any:
        """Applies the key rules at all depths, and the card rule to strings."""
        if isinstance(value, str):
            return self.scrub_card_numbers(value)
        if isinstance(value, dict):
            return {
                key: FILTERED
                if isinstance(key, str) and self.is_sensitive(key)
                else self.scrub(item)
                for key, item in value.items()
            }
        if isinstance(value, list):
            return [self.scrub(item) for item in value]
        return value

    def scrub_deep(self, value: Any) -> Any:
        """Applies the key rules to the keys and the text rules to the strings."""
        if isinstance(value, str):
            return self.scrub_text(value)
        if isinstance(value, dict):
            return {
                key: FILTERED
                if isinstance(key, str) and self.is_sensitive(key)
                else self.scrub_deep(item)
                for key, item in value.items()
            }
        if isinstance(value, list):
            return [self.scrub_deep(item) for item in value]
        return value

    def scrub_text(self, text: str) -> str:
        """Applies the text rules to free text, for example an exception message."""
        if not text:
            return text
        return self.scrub_card_numbers(self._scrub_values(text))

    def scrub_url(self, url: str) -> str:
        """Scrubs a URL: the user info, the token-like path parts and the query."""
        fragment = ""
        if "#" in url:
            url, fragment = url.split("#", 1)
            fragment = "#" + fragment
        query: str | None = None
        if "?" in url:
            url, query = url.split("?", 1)
        url = self.scrub_path(self._scrub_values(url))
        return url + ("" if query is None else "?" + self.scrub_query_string(query)) + fragment

    def scrub_query_string(self, query: str) -> str:
        out = []
        for pair in query.split("&") if query else []:
            name, sep, value = pair.partition("=")
            if self.is_sensitive(unquote_plus(name)):
                out.append(name + "=" + FILTERED)
            elif sep:
                decoded = unquote_plus(value)
                out.append(name + "=" + FILTERED if self.scrub_text(decoded) != decoded else pair)
            else:
                out.append(pair)
        return "&".join(out)

    def scrub_path(self, url: str) -> str:
        """A path part that looks like a token becomes [Filtered]."""
        match = _SCHEME_HOST.match(url)
        start = match.end() if match else 0
        parts = [
            FILTERED if _is_token_like(part) else self.scrub_text(part)
            for part in url[start:].split("/")
        ]
        return url[:start] + "/".join(parts)

    def scrub_body(self, body: str, form: bool = False) -> str:
        """Scrubs a request body that is a string."""
        if body.lstrip().startswith(("{", "[")):
            try:
                decoded = json.loads(body)
            except (ValueError, RecursionError):
                return self.scrub_text(self.filter_json_keys(body))
            if isinstance(decoded, (dict, list)):
                scrubbed = self.scrub_deep(decoded)
                return json.dumps(scrubbed, ensure_ascii=False, separators=(",", ":"))
        if form or _is_pairs(body):
            return self.scrub_query_string(body)
        return self.scrub_text(body)

    def filter_json_keys(self, text: str) -> str:
        """Applies the key rules to JSON text that does not parse."""
        length = len(text)
        out: list[str] = []
        copied = 0
        index = 0
        while index < length:
            if text[index] != '"':
                index += 1
                continue
            key_end = _json_string_end(text, index)
            colon = _skip_space(text, key_end)
            if colon >= length or text[colon] != ":":
                index = key_end
                continue
            quoted = text[index:key_end]
            try:
                key = json.loads(quoted)
            except ValueError:
                key = quoted.strip('"')
            if not self.is_sensitive(key if isinstance(key, str) else quoted.strip('"')):
                index = colon + 1
                continue
            value_start = _skip_space(text, colon + 1)
            value_end = _json_value_end(text, value_start)
            out.append(text[copied:value_start] + '"' + FILTERED + '"')
            copied = value_end
            index = max(value_end, value_start + 1)
        return text if copied == 0 else "".join(out) + text[copied:]

    def scrub_card_numbers(self, text: str) -> str:
        if not any(char.isdigit() for char in text):
            return text
        return _CARD.sub(_card_replacement, text)

    def _scrub_values(self, text: str) -> str:
        if any(mark in text for mark in _API_KEY_MARKS):
            text = _API_KEY.sub(FILTERED, text)
        lower = text.lower()
        if not any(mark in text for mark in "@=:$") and not any(
            mark in lower for mark in ("eyj", "rb", "mt", "bearer")
        ):
            return text
        text = _filter_url_passwords(text)
        for pattern, replacement in _VALUE_PATTERNS:
            text = pattern.sub(replacement, text)
        text = _filter_web_tokens(text)
        for pattern, replacement in _LATER_PATTERNS:
            text = pattern.sub(replacement, text)
        text = _KEY_VALUE.sub(self._key_value_replacement, text)
        return _filter_emails(text)

    def _key_value_replacement(self, match: re.Match[str]) -> str:
        quote = match.group(1) or ""
        key = match.group(2)
        separator = match.group(3) or ""
        # "key: value" with no quotes is often prose, for example "code: 'E1'".
        prose = quote == "" and separator.strip() == ":"
        if prose or not self.is_sensitive(key):
            return match.group(0)
        if match.group(5) == "=":
            return quote + key + quote + "=" + FILTERED
        value_quote = (match.group(4) or "")[:1]
        return quote + key + quote + separator + value_quote + FILTERED + value_quote


def _filter_url_passwords(text: str) -> str:
    """Replaces each URL password. It reads each character a fixed number of times."""
    out: list[str] = []
    done = 0
    searched = 0
    while (at := text.find("://", searched)) != -1:
        match = _USER_INFO.match(text, at)
        first = searched + len(text[searched:at].rstrip(_SCHEME))
        if match is None or _SCHEME_START.search(text, first, at) is None:
            searched = at + 3
            continue
        out.append(text[done : match.end(1)] + FILTERED + "@")
        done = searched = match.end()
    return "".join(out) + text[done:] if out else text


def _filter_emails(text: str) -> str:
    """Replaces each email address. It reads each character a fixed number of times."""
    out: list[str] = []
    done = 0
    searched = 0
    while (at := text.find("@", searched)) != -1:
        # A local part has no "@", so it starts after the "@" before it.
        before = text[searched:at]
        start = searched + len(before.rstrip(_EMAIL_LOCAL))
        match = _EMAIL_DOMAIN.match(text, at) if start < at else None
        if match is None:
            searched = at + 1
            continue
        out.append(text[done:start] + FILTERED)
        done = searched = match.end()
    return "".join(out) + text[done:] if out else text


def _filter_web_tokens(text: str) -> str:
    """Replaces each JSON Web Token. It reads each character a fixed number of times."""
    out: list[str] = []
    done = 0
    searched = 0
    while (dot := text.find(".eyJ", searched)) != -1:
        # The first part has no ".", so it starts after the "." before it.
        begin = max(done, text.rfind(".", searched, dot) + 1, searched)
        first = begin + len(text[begin:dot].rstrip(_JWT_PART))
        head = _JWT_START.search(text, first, dot)
        end = _JWT_END.match(text, dot) if head is not None else None
        if head is None or end is None:
            searched = dot + 1
            continue
        out.append(text[done : head.start()] + FILTERED)
        done = searched = end.end()
    return "".join(out) + text[done:] if out else text


def _card_replacement(match: re.Match[str]) -> str:
    digits = "".join(char for char in match.group(0) if char.isdigit())
    return FILTERED if _luhn(digits) else match.group(0)


def _luhn(digits: str) -> bool:
    if not 13 <= len(digits) <= 19:
        return False
    total = 0
    for position, char in enumerate(reversed(digits)):
        digit = int(char)
        if position % 2 == 1:
            digit *= 2
            if digit > 9:
                digit -= 9
        total += digit
    return total % 10 == 0


def _is_token_like(part: str) -> bool:
    return (
        len(part) >= 32
        and _TOKEN_PART.match(part) is not None
        and any(char.isdigit() for char in part)
        and part.count("-") + part.count("_") <= 3
        and _UUID.match(part) is None
    )


def _is_pairs(text: str) -> bool:
    if not text:
        return False
    for pair in text.split("&"):
        name, sep, _ = pair.partition("=")
        if not sep or not name or any(char.isspace() for char in name):
            return False
    return True


def _json_string_end(text: str, start: int) -> int:
    length = len(text)
    index = start + 1
    while index < length:
        if text[index] == "\\":
            index += 2
        elif text[index] == '"':
            return index + 1
        else:
            index += 1
    return length


def _json_value_end(text: str, start: int) -> int:
    length = len(text)
    if start >= length:
        return start
    first = text[start]
    if first == '"':
        return _json_string_end(text, start)
    if first in "{[":
        depth = 0
        index = start
        while index < length:
            char = text[index]
            if char == '"':
                index = _json_string_end(text, index)
                continue
            if char in "{[":
                depth += 1
            elif char in "}]":
                depth = max(0, depth - 1)
                if depth == 0:
                    return index + 1
            index += 1
        return length
    index = start
    while index < length and text[index] not in ",}] \t\n\r":
        index += 1
    return index


def _skip_space(text: str, start: int) -> int:
    length = len(text)
    while start < length and text[start] in " \t\n\r":
        start += 1
    return start

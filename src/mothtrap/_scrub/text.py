"""The rules for the known forms of a secret in a text.

They read a token, a private key, an email address and the password of a URL.
"""

from __future__ import annotations

import base64
import binascii
import re
import unicodedata
from typing import TYPE_CHECKING

from mothtrap._scrub import fields, keys, logins
from mothtrap._scrub.cards import filter_all_cards, filter_cards
from mothtrap._scrub.source import FILTERED, Edits, Source
from mothtrap._scrub.user_info import filter_token, filter_user_info
from mothtrap._scrub.webhooks import filter_webhooks

if TYPE_CHECKING:
    from mothtrap._scrub.rules import Rules

_NO_CASE = re.IGNORECASE | re.ASCII

# The password of a URL. In JSON text, each "/" can have backslashes before it.
_USER_INFO = re.compile(r"(?<=[A-Za-z0-9+.\-])(:\\*/\\*/[^\s/:@]*):[^\s/@]+@", re.ASCII)
# The token of a Telegram bot.
_BOT_TOKEN = re.compile(r"\b[0-9]{8,12}:AA[A-Za-z0-9_\-]{33}", re.ASCII)
# A JSON Web Token: two base64url parts that start with {" and a signature. The start and the
# rest are two patterns, because one pattern reads "eyJ-eyJ-eyJ-" again from each "eyJ".
_JWT_START = re.compile(r"\beyJ[A-Za-z0-9_\-]+", re.ASCII).search
_JWT_REST = re.compile(r"\.eyJ[A-Za-z0-9_\-]+\.[A-Za-z0-9_\-]*").match
# The tokens with a fixed start.
_TOKEN = re.compile(
    r"\b(?:"
    # Mothtrap: mts_ and mtp_, or rbs_ and rbp_ from before the rename.
    r"(?:mt|rb)[sp]_[0-9a-f]{32}\b"
    # AWS.
    r"|(?:AKIA|ASIA)[A-Z0-9]{16}\b"
    # Stripe, and the secret of its webhooks.
    r"|(?:sk|rk)_(?:live|test)_[A-Za-z0-9]{10,}"
    r"|whsec_[A-Za-z0-9+/=]{16,}"
    # GitHub and GitLab.
    r"|gh[pousr]_[A-Za-z0-9]{36,}"
    r"|github_pat_[A-Za-z0-9_]{22,}"
    r"|glpat-[A-Za-z0-9_\-]{20,}"
    # Slack.
    r"|xox[abeoprs]-[A-Za-z0-9\-]{10,}"
    r"|xapp-[0-9]-[A-Za-z0-9\-]{10,}"
    # OpenAI and Anthropic.
    r"|sk-(?:(?:proj|ant|svcacct|admin)-[A-Za-z0-9_\-]{20,}|[A-Za-z0-9]{32,})"
    # Google.
    r"|AIza[0-9A-Za-z_\-]{35}"
    # A Laravel key of 32 or 16 bytes.
    r"|base64:(?:[A-Za-z0-9+/]{43}=|[A-Za-z0-9+/]{22}==))",
    re.ASCII,
)
# The text that a match of _TOKEN needs. This search is faster.
_TOKEN_HINT = re.compile(
    "[sp]_|AKIA|ASIA|k_live_|k_test_|whsec_|gh[our]_|github_pat_|glpat-|xox|xapp-|sk-|AIza|base64:"
).search
# The hash of a password: bcrypt and Argon2.
_HASH = re.compile(
    r"\$2[abxy]?\$[0-9]{2}\$[./A-Za-z0-9]{22,}|\$argon2(?:id|i|d)\$[A-Za-z0-9=,$./+]+"
)
_BEARER = re.compile(r"\b(bearer)\s+([A-Za-z0-9._~+/=|\-]{8,})", _NO_CASE)
_BASIC = re.compile(r"\b(basic\s+)([A-Za-z0-9+/]{2,}={0,2})", _NO_CASE)
_NO_WORD = re.compile(r"[0-9._~+/=|\-]").search

_KEY_NAME = "[A-Z0-9 ]{0,40}PRIVATE KEY(?: BLOCK)?-----"
_KEY_BEGIN = re.compile(f"-----BEGIN {_KEY_NAME}").search
# The line after the body of a private key.
_KEY_LINE = re.compile(f"-----(?:END {_KEY_NAME}|BEGIN )").search
# "+" can be in the text before the body and in the body. So the rules match this text one time,
# and no search goes back into it.
_KEY_PREFIX = re.compile(r"""(?:[\s:;,"'`+>|*#]|\\+[nr])*""", re.ASCII).match
# The first characters of the body of a private key with no END line. The lines of an encrypted key
# and of a PGP key can come before the body, for example "DEK-Info: AES-256-CBC,0A1B". In code and
# in JSON text, each line can be a string. The last two parts are a body that a limit cut after
# some characters.
_KEY_HEADER = "(?i:proc-type|dek-info|version|comment|hash|charset|messageid):"
_KEY_BODY = re.compile(
    rf"(?:{_KEY_HEADER}(?s:.*?)(?<![A-Za-z0-9+/=]))?[A-Za-z0-9+/=]{{16,}}(?:[^A-Za-z0-9+/=:]|\Z)"
    rf"|(?:{_KEY_HEADER}(?s:.*)(?:[\n\r]|\\[nr]))?[A-Za-z0-9+/=]+(?:\.\.\.|\u2026)\Z"
    r"""|(?<=[nr\s])[A-Za-z0-9+/=]{4,}(?:\\+[nr]|[\s"'])*\Z""",
    re.ASCII,
).match
# Each line can have other text before the key, for example the time of a log. A part of a key is a
# long word with a capital, a small letter and a digit. A path such as "/etc/ssl/private/server" is
# not a part of a key.
_KEY_WORD = re.compile(
    r"(?<![A-Za-z0-9+/=])(?!/)(?=[a-z0-9+/=]*[A-Z])(?=[A-Z0-9+/=]*[a-z])(?=[A-Za-z+/=]*[0-9])"
    r"[A-Za-z0-9+/=]{16}"
    r"|(?<![A-Za-z0-9+])(?=[a-z0-9+]*[A-Z])(?=[A-Z0-9+]*[a-z])(?=[A-Za-z+]*[0-9])[A-Za-z0-9+]{16}"
    r"|[A-Za-z0-9+]{40}"
).search

# A filtered value after a key, in JSON text that is a value of other JSON text.
_ESCAPED_VALUE = re.compile(r"""(?<!\\)(\\+)"\s*:\s*\1"\[Filtered\]""").search
# The name in the login of a URL, after the rules for a login filtered the password.
_LOGIN_NAME = re.compile(
    r"[A-Za-z0-9._%+~\-]{0,64}(?::|%3A)\[Filtered\]((?:@|%40)[A-Za-z0-9.\-\[])", _NO_CASE
).sub

_EMAIL_LOCAL = "abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789._%+-"
_EMAIL_DOMAIN = re.compile(r"@[A-Za-z0-9\-]+(?:\.[A-Za-z0-9\-]+)*\.[A-Za-z]{2,}").match

_HOST_END = re.compile(r"[a-z][a-z0-9+.\-]*://[^/]*", _NO_CASE).match


def filter_text(text: str, parent: str, rules: Rules, is_id: bool = False) -> str:
    """Applies all the rules for a text.

    ``parent`` is the key that has the text. ``is_id`` tells that the text is the id of a user.
    Many ids have 13 to 19 digits, so the card rule does not apply.
    """
    has_colon = ":" in text
    has_address = has_colon and "@" in text
    has_encoded_address = "%" in text and ("%40" in text or "%2540" in text)
    if "/" in text or "%" in text:
        text = filter_webhooks(text)
    if has_address:
        text = _USER_INFO.sub(rf"\1:{FILTERED}@", logins.of_urls(text))
    if has_encoded_address:
        text = logins.of_urls(text, True)
    text = _filter_tokens(text, has_colon)
    if "PRIVATE KEY" in text:
        text = filter_private_keys(text)
    if "=" in text or ":" in text:
        text = fields.filter_fields(text, parent, 0, rules)
        if f'\\"{FILTERED}' in text:
            text = _filter_open_values(text)
    if "</" in text:
        text = fields.filter_tags(text, rules)
    lower = text.lower()
    if "basic" in lower:
        text = _BASIC.sub(_basic, text)
    if "--" in text:
        text = fields.filter_options(text, rules)
    if has_address:
        text = filter_user_info(logins.of_hosts(text))
    if has_encoded_address:
        text = logins.of_hosts(text, True)
    if "@" in text:
        text = filter_token(text)
    if is_id:
        return text
    if rules.of_user:
        # The app gives the address of a user on purpose.
        return filter_cards(text, bool(parent) and keys.is_phone_id(parent), True)
    if has_colon and (f"{FILTERED}@" in text or f"{FILTERED}%40" in text):
        text = _LOGIN_NAME(rf"{FILTERED}\1", text)
    return filter_all_cards(text if rules.keeps_emails else filter_emails(text))


def _filter_tokens(text: str, has_colon: bool) -> str:
    if has_colon and ":AA" in text:
        text = _BOT_TOKEN.sub(FILTERED, text)
    if "eyJ" in text:
        text = _filter_web_tokens(text)
    if _TOKEN_HINT(text):
        text = _TOKEN.sub(FILTERED, text)
    if "bearer" in text.lower():
        text = _BEARER.sub(_bearer, text)
    return _HASH.sub(FILTERED, text) if "$" in text else text


def _bearer(match: re.Match[str]) -> str:
    # "Bearer authentication" is not a token.
    return f"{match.group(1)} {FILTERED}" if _NO_WORD(match.group(2)) else match.group()


def _filter_web_tokens(text: str) -> str:
    edits = Edits(text)
    index = 0
    while (start := _JWT_START(text, index)) is not None:
        index = start.end()
        rest = _JWT_REST(text, index)
        if rest is not None:
            index = rest.end()
            edits.replace(start.start(), index, FILTERED)
    return edits.finish()


def _basic(match: re.Match[str]) -> str:
    """The text after "Basic" is a secret when it is the base64 form of user:password."""
    encoded = match.group(2).rstrip("=")
    if len(encoded) % 4 == 1:
        encoded = encoded[:-1]
    try:
        login = base64.b64decode(encoded + "=" * (-len(encoded) % 4)).decode()
    except (ValueError, binascii.Error):
        return match.group()
    is_text = ":" in login and not any(unicodedata.category(char) == "Cc" for char in login)
    return f"{match.group(1)}{FILTERED}" if is_text else match.group()


def _filter_open_values(text: str) -> str:
    """Filters the text after a secret in JSON-escaped text when the secret has no end quote.

    The secret in "{\\"token\\":\\"ab"cd" can go on after the quote that has no backslash.
    """
    edits = Edits(text)
    index = 0
    while (value := _ESCAPED_VALUE(text, index)) is not None:
        index = value.end()
        quote = value.group(1) + '"'
        if not text.startswith(quote, index):
            end = text.find(quote, index)
            end = len(text) if end == -1 else end
            edits.replace(index, end, "")
            index = end
    return edits.finish()


def filter_emails(text: str) -> str:
    """Filters the email addresses.

    The server filters them only with the setting "Hide email addresses". The search reads each
    character a fixed number of times.
    """
    if "@" not in text:
        return text
    edits = Edits(text)
    index = 0
    while (at := text.find("@", index)) != -1:
        # A name has no "@", so it starts after the "@" before it.
        start = index + len(text[index:at].rstrip(_EMAIL_LOCAL))
        domain = _EMAIL_DOMAIN(text, at) if start < at else None
        index = at + 1
        if domain is not None:
            index = domain.end()
            edits.replace(start, index, FILTERED)
    return edits.finish()


def filter_private_keys(text: str) -> str:
    """Filters each private key in PEM form, also when its end is cut.

    A text about the start line stays. The body of a key ends at the next BEGIN line, so the
    loop reads each part one time.
    """
    source = Source(text)
    edits = Edits(text)
    length = len(text)
    start = 0
    while (begin := _KEY_BEGIN(text, start)) is not None:
        body = begin.end()
        line = _KEY_LINE(text, body)
        line_end = line.end() if line else length
        source.count(line_end - start)
        if source.is_over():
            edits.replace(start, length, FILTERED)
            break
        if line and line.group().startswith("-----END"):
            end = line_end
        else:
            end = line.start() if line else length
            if not _starts_key(text, body, end) and _KEY_WORD(text, body, end) is None:
                start = body
                continue
        edits.replace(begin.start(), end, FILTERED)
        start = end
    return edits.finish()


def _starts_key(text: str, start: int, end: int) -> bool:
    """True when the text starts with the body of a private key."""
    prefix = _KEY_PREFIX(text, start, end)
    return _KEY_BODY(text, prefix.end() if prefix else start, end) is not None


def host_length(url: str) -> int:
    """The length of the scheme and the host at the start of a URL."""
    match = _HOST_END(url)
    return match.end() if match else 0

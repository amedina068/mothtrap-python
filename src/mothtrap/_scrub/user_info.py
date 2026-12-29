"""A login that the rules of the server do not find: "//ana:hunter2@proxy" and "ana:x9@db:5432".

The host has no dot, is an IP address, or has a port after it.
"""

from __future__ import annotations

import re

from mothtrap._scrub import facts
from mothtrap._scrub.source import FILTERED

# The patterns read one word, from the "@" before to the next "@". Each one stops at the next
# slash or at the next "@". In a JSON text, a slash has backslashes.
_WORD = re.compile(r"""[^\s"'`<>]+""")
# A ":" that is not before the port of http://host:8080/path@2, and not in "://".
_COLON = r""":(?![0-9]{1,5}\\*[/,;)\]}]|\\*/\\*/)"""
_LINK = re.compile(r"(?<!/)/\\*/(?=[^/?#:\[]*" + _COLON + ".)").search
_NAME_AND_PASSWORD = re.compile(r"/\\*/([^/?#:]*:[^/?#]*)\Z|:\\*/\\*/([^/?#]+)\Z").search
# The rest of a password that has an "@".
_REST = re.compile(rf"[^/?#@]*@|[^/?#:\[@]*{_COLON}[^@]*@").match
# The name in name:password@host with no "//". A Windows path is not a password.
_USER_NAME = re.compile(r"(?<![\w.%+~\]\-])\[?([\w.%+~\]\-]+):(?=[^\\])").finditer
# These names are usual before an address, for example 10:30@office. Then only a port after
# the host shows that the text is a password.
_NO_USER_NAME = re.compile(
    r"(?:[0-9]+|mailto|e?mail|correo|to|from|cc|bcc|npm|sips?|xmpp|acct)\Z", re.IGNORECASE
).match
_HOST_AND_PORT = re.compile(r"[\w.\-]+:[0-9]").match
# The version in workspace:utils@1.0.0 is not a host.
_HOST = re.compile(
    r"""
    (?:[0-9]{1,3}\.){3}[0-9]{1,3}(?![\w\-]|\.[\w\-])
    |\[[0-9a-f.]*:[0-9a-f:.]*\]
    |[0-9a-f:]*::
    |localhost(?![\w\-]|\.[\w\-])
    |(?!v?[0-9]+(?:\.[0-9]+)+(?:\.[a-z]+)?(?![\w.]))(?=[0-9.]*[a-z_\-])[\w.\-]+:[0-9]{1,5}(?!\w)
    """,
    re.IGNORECASE | re.VERBOSE | re.ASCII,
).match
# The digest of an image after the "@": nginx:1.25@sha256:...
_DIGEST = re.compile(r"sha[0-9]+:").match
# logins.of_hosts() reads a login before such a host. It can be an email address.
_FULL_HOST = re.compile(r"(?:[A-Za-z0-9\-]+\.)+[A-Za-z]{2,}(?!:[0-9])").match
# With one of these passwords, the token is in the place of the user, for example
# https://TOKEN:x-oauth-basic@github.com.
_NO_PASSWORDS = frozenset(("", "x", "X", "x-oauth-basic"))
_MAX_HOST = 300
# A token before a host. The "/" or ":" after the host shows that the text is no email address.
_TOKEN = re.compile(
    r"(?<![\w.%+\-])[A-Za-z0-9_\-]{16,}(?=@[A-Za-z0-9.\-]{1,253}[/:])", re.ASCII
).sub


def is_name(user: str, password: str) -> bool:
    """False when the user of a login is a token."""
    return bool(user) and password not in _NO_PASSWORDS


def filter_user_info(text: str) -> str:
    """Filters the password of each login that logins.py does not find."""
    return _WORD.sub(_filter_word, text)


def filter_token(text: str) -> str:
    """Filters a random text before a host, for example a token in "x@github.com/acme"."""
    return _TOKEN(lambda match: FILTERED if facts.is_random(match.group()) else match.group(), text)


def _filter_word(match: re.Match[str]) -> str:
    word = match.group()
    if "@" not in word:
        return word
    out: list[str] = []
    done = 0
    # The index after the last "@" of a password that has an "@".
    end = 0
    while (at := word.find("@", done)) != -1:
        before = word[done:at]
        done = at + 1
        if end < done:
            end = done
            while (rest := _REST(word, end)) is not None:
                end = rest.end()
        size = 0
        if _DIGEST(word, done) is None:
            size = _login_size(before, word[end : end + _MAX_HOST])
        login = before[len(before) - size :]
        if size and FILTERED not in login:
            name, _, password = login.partition(":")
            before = before[: len(before) - size]
            before += f"{name}:{FILTERED}" if ":" in login and is_name(name, password) else FILTERED
            done = end
        out.append(before + "@")
    return "".join(out) + word[done:]


def _login_size(before: str, after: str) -> int:
    """The length of the login before an "@", or 0. ``after`` starts with the host."""
    is_host = _HOST(after) is not None
    if not is_host and before.endswith(":"):
        # logins.py does not read a password that ends with ":".
        is_host = _FULL_HOST(after) is not None
    link = _LINK(before)
    if not is_host and before.endswith(("[", "(", "/")):
        # The "@" of an XPath: //ns:item[@id=1] and //ns:item/@id.
        return 0
    if (login := _NAME_AND_PASSWORD(before)) is not None:
        return len(login.group(1) or login.group(2))
    if link is not None and not _FULL_HOST(after):
        return len(before) - link.end()
    if not is_host:
        return 0
    start = max(before.rfind(mark) for mark in "/?#") + 1
    has_port = _HOST_AND_PORT(after) is not None
    for name in _USER_NAME(before, start):
        if has_port or not (_NO_USER_NAME(name.group(1)) or before[-1] in ",;([{"):
            return len(before) - name.start()
    return 0

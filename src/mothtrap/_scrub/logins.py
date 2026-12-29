"""The login of a URL or of a host, also in percent-encoded text.

For example "https://ana@example.com:hunter2@host" and "ana:hunter2@host.com". An email
address stays, so these rules must tell a password from the name of an address.
"""

from __future__ import annotations

import re
from typing import NamedTuple

from mothtrap._scrub.source import FILTERED, SPACE, Chars, Edits, is_alnum, is_digits
from mothtrap._scrub.user_info import is_name

_NO_CASE = re.IGNORECASE | re.ASCII

# The text between the scheme and the login of a URL. JSON text can have "\/".
_URL_START = re.compile(r":\\*/\\*/").search
# _URL_START in percent-encoded text, also when the text is encoded two times.
_ENCODED_URL_START = re.compile("(?::|%(?:25)*3a)(?:%(?:25)*2f){2}", _NO_CASE).search

# "user:password@host.com" with no scheme. The password goes to the last "@" before a host.
_LOGIN = r"([A-Za-z0-9._%+\-]*):([^\s:]+)@(?:[A-Za-z0-9\-]+\.)+[A-Za-z]{2,}"
_LOGIN_HERE = re.compile(_LOGIN, re.ASCII).match
# A match starts at the start of a run of name characters, so the pattern reads a long run one
# time.
_LOGIN_NEXT = re.compile(rf"(?<![A-Za-z0-9._%+\-]){_LOGIN}", re.ASCII).search

# The user and all the characters that a password and its host can have in percent-encoded
# text.
_ENCODED_LOGIN = (
    r"([a-z0-9._+\-]*)%(?:25)*3a"
    r"((?:[a-z0-9._~+!*$\-]+"
    "|%(?:25)*(?:[489a-f][0-9a-f]|2[1-9a-f]|3[0-9b-f]|5[0-9a-f]|6[0-9a-f]|7[0-9a-e]))+)"
)
_ENCODED_HERE = re.compile(_ENCODED_LOGIN, _NO_CASE).match
_ENCODED_NEXT = re.compile(rf"(?<![a-z0-9._+\-]){_ENCODED_LOGIN}", _NO_CASE).search
_ENCODED_HOST = re.compile(r"%(?:25)*40(?=((?:[a-z0-9\-]+\.)+[a-z]{2,}))", _NO_CASE).finditer

_CODE = re.compile("%(?:25(?=[0-9a-f]{2}))*([0-9a-f]{2})", _NO_CASE)

# The full host of an address.
_HOST = re.compile(r"(?:[A-Za-z0-9\-]+\.)+[A-Za-z]{2,}").fullmatch
_NUMBERS = re.compile(r"[0-9]{1,3}(?:\.[0-9]{1,3}){3}").fullmatch

# The words before a colon and an address: "to:ana@example.com".
_LABEL = re.compile(
    "(?<![a-z])(?:mailto|emails?|mail|correo|to|from|cc|bcc|customer|contact|recipient|sender"
    r"|sips?|acct|xmpp)\Z",
    _NO_CASE,
).search
# More words before an "=" and an address: "log:user=ana@example.com".
_NAME = re.compile(r"(?<![a-z])(?:user|username|login|owner|author)\Z", _NO_CASE).search

# The marks between two parts of a text such as "10:30,ana@example.com". A password can also
# have them.
_MARKS = Chars(",;&?#(|")
_COMMAS = Chars(",;")
# More marks of a password. In other texts, they are around an address or in a path.
_BRACKETS = Chars(")/[]{}'\"`<>\\")
_PERCENT = Chars("%")
_LIST_MARKS = Chars(",;()[]")
_CLOSES = {"<": ">", ">": "<", "[": "]", "{": "}"}

_STOPS = re.compile("[^<>@:/?#\"'` \t\n\f\r&]*").match
_ENCODED_STOPS = re.compile("[^<>@:/?#\"'` \t\n\f\r&%]*").match
_PORT = re.compile(r"[0-9\[\]:\\]*").fullmatch
_BACKSLASHES = re.compile(r"\\*").match
_STRING_END = re.compile(r"""["'`](?=[,;)\]}>\\]|\Z)|<(?=/)""").search
_OTHER_SCHEME = re.compile(r"(?:https?|wss?)://\Z").search
_LOCAL_HOST = re.compile(r"(?<![a-z])localhost\Z", _NO_CASE).search
_FIELD_NAME = re.compile("[A-Za-z_]{2,}").fullmatch
_TIME = re.compile(r"[0-9][0-9.+\-Z]*").fullmatch
_MAILBOX = re.compile(r"[A-Za-z0-9._%+\-]+").fullmatch
_LAST_PART = re.compile("[@=,;&?#]")

_MAX_PORT_DIGITS = 5
# The longest part of a time after its last ":", for example "55.123456+00".
_MAX_SECONDS = 16


def is_host(text: str) -> bool:
    """True for a full host: "db.example.com", "localhost" and "10.0.0.5"."""
    return text.lower() == "localhost" or _HOST(text) is not None or _NUMBERS(text) is not None


def _has(text: str, chars: Chars) -> bool:
    return not chars.values.isdisjoint(text)


def _after_last(text: str, chars: Chars) -> int:
    """The index after the last character of the list, or 0."""
    index = len(text)
    while index and text[index - 1] not in chars.values:
        index -= 1
    return index


def of_urls(text: str, encoded: bool = False) -> str:
    """Filters the password of each URL.

    If the user is an address, or if the login has no password, the full login is filtered: it
    can be a token. The host stays. ``encoded`` tells that the text has "%40" or "%2540" in
    place of "@".
    """
    edits = Edits(text)
    index = 0
    search = _ENCODED_URL_START if encoded else _URL_START
    while (match := search(text, index)) is not None:
        start = index = match.end()
        if match.start() == 0 or not is_alnum(text[match.start() - 1]):
            continue
        login = _read_login(text, start, encoded)
        index = login.end
        if login.at is None:
            continue
        begin = start
        if login.colon is not None and login.colon < login.at:
            user = text[start : login.colon]
            password = text[login.password : login.at]
            has_name = not user or is_name(user, password)
            if has_name and not login.has_address and "%40" not in user:
                begin = login.password
        elif _has(text[start : login.at], _LIST_MARKS):
            # A list of hosts is not a login.
            continue
        if begin < login.at and text[begin : login.at] != FILTERED:
            edits.replace(begin, login.at, FILTERED)
    return edits.finish()


class _Login(NamedTuple):
    # The first ":", and the index after it.
    colon: int | None
    password: int
    # The last "@".
    at: int | None
    # True when the user has an "@".
    has_address: bool
    end: int


def _read_login(text: str, start: int, encoded: bool) -> _Login:
    """Reads the login that starts at the index.

    It goes to the last "@" before a "/", a "?", a "#", a quote or white space. A password can
    also have these marks, but no white space. So the login goes on after a mark when the text
    before the mark is not a host or a port, and more text with an "@" follows.
    """
    colon: int | None = None
    at: int | None = None
    password = start
    has_address = False
    # The start of the text that _is_host_piece() did not read. It is after the last "@", after a
    # ":" or after the last mark.
    piece = start
    after_colon = False
    # The text before the last mark is a part of a password.
    is_open = False
    index = start
    length = len(text)
    stops = _ENCODED_STOPS if encoded else _STOPS
    while True:
        found = stops(text, index)
        index = found.end() if found else length
        if index >= length:
            break
        char, following = _character(text, index, encoded)
        if char in "<>" or char in SPACE:
            break
        if encoded and following == index + 1 and char in "&\"'":
            # In encoded text, this mark ends the parameter that has the URL.
            break
        if char == "@":
            at = index
            piece = following
            after_colon = is_open = False
        elif char == ":":
            if _starts_url(text, following, encoded):
                break
            if colon is None:
                colon = index
                password = following
                has_address = at is not None
                piece = following
                after_colon = True
                is_open = False
            elif at is not None:
                piece = following
                after_colon = True
                is_open = False
        elif char in "/?#\"'`":
            if (at is None and colon is None) or _is_host_piece(
                text[piece:index], after_colon, is_open, encoded
            ):
                break
            piece = following
            is_open = True
        index = following
    return _Login(colon, password, at, has_address, min(index, length))


def _is_host_piece(piece: str, after_colon: bool, is_open: bool, encoded: bool) -> bool:
    """True when the text is a host or a port, and not a part of a password.

    ``is_open`` tells that a part of the password is before this text. Then it cannot be a port.
    """
    if after_colon:
        return not is_open and _PORT(_decoded(piece) if encoded else piece) is not None
    if not is_open and piece.lower() == "localhost":
        return True
    return "." in (_decoded(piece) if encoded else piece)


def _character(text: str, index: int, encoded: bool) -> tuple[str, int]:
    """The character at the index and the index after it.

    In encoded text, "%40" and "%2540" are "@".
    """
    char = text[index : index + 1]
    if encoded and char == "%":
        match = _CODE.match(text, index)
        if match is not None:
            return chr(int(match.group(1), 16)), match.end()
    return char, index + 1


def _decoded(text: str) -> str:
    """Decodes a percent-encoded text."""
    return _CODE.sub(lambda match: chr(int(match.group(1), 16)), text)


def _starts_url(text: str, index: int, encoded: bool) -> bool:
    """True for the two "/" of a URL. They come after its first ":"."""
    for _ in range(2):
        slashes = _BACKSLASHES(text, index)
        char, index = _character(text, slashes.end() if slashes else index, encoded)
        if char != "/":
            return False
    return True


class _HostLogin(NamedTuple):
    start: int
    user: str
    first: int
    password: str
    # The end of the host.
    end: int


def of_hosts(text: str, encoded: bool = False) -> str:
    """Filters the password of each "user:password@host.com".

    An address after a label stays, but not before a port or a path: "email:ana@example.com".
    The rules for a key with a value come first, because they can filter more:
    "password: a:b@host.com".
    """
    edits = Edits(text)
    index = 0
    limit = length = len(text)
    while (found := _find_host_login(text, index, limit, encoded)) is not None:
        first = found.first
        if limit == length and (match := _STRING_END(found.password, 1)) is not None:
            # The text has a login before the end of the string, or no login.
            index = found.start
            limit = first + match.start()
            if _find_host_login(text, index, limit, encoded) is None:
                index = limit
                limit = length
            continue
        index = max(found.end, limit) if limit < length else found.end
        limit = length
        end = first + len(found.password)
        clear = _decoded(found.password) if encoded else found.password
        mark, following = _character(text, found.end, encoded)
        is_server = mark == "/" or (
            mark == ":" and is_digits(_character(text, following, encoded)[0])
        )
        if not encoded and _is_list(clear):
            # Only the first address of a list can be a login.
            is_server = False
            clear = clear.partition("@")[0]
            end = first + len(clear)
        if _has(clear, _BRACKETS):
            if not _is_password_with_brackets(found.user, clear, text, found.start, mark):
                # A login can start in this text: "smtp://ana@a.test:hunter2@b.test".
                index = first + _after_last(found.password, _PERCENT if encoded else _BRACKETS)
                continue
            is_server = True
        if (
            not found.user
            and text[max(0, found.start - 1) : found.start] == ":"
            and _are_mailboxes(clear, _MARKS)
        ):
            # "Mailer::send(ana@example.com)"
            continue
        if _is_password(found.user, clear, is_server):
            is_user = not found.user or is_name(found.user, clear)
            edits.replace(first if is_user else found.start, end, FILTERED)
    return edits.finish()


def _find_host_login(text: str, index: int, limit: int, encoded: bool) -> _HostLogin | None:
    if not encoded:
        match = _LOGIN_HERE(text, index, limit) or _LOGIN_NEXT(text, index, limit)
        if match is None:
            return None
        return _HostLogin(
            match.start(), match.group(1), match.start(2), match.group(2), match.end()
        )
    while (
        match := _ENCODED_HERE(text, index, limit) or _ENCODED_NEXT(text, index, limit)
    ) is not None:
        rest = match.group(2)
        first = match.start(2)
        last = None
        for host in _ENCODED_HOST(rest):
            last = host
        if last is not None and last.start() > 0:
            password = rest[: last.start()]
            return _HostLogin(match.start(), match.group(1), first, password, first + last.end(1))
        index = first
    return None


def _is_password_with_brackets(user: str, text: str, full: str, start: int, after: str) -> bool:
    """Tells if the text between a colon and an "@" is a password.

    The text has a mark of _BRACKETS. The user starts at ``start`` in ``full``, and ``after``
    is the character after the host.
    """
    before = full[start - 1] if start else ""
    is_url = before == "/"
    # "email":"ana@example.com", to:<ana@example.com> and https://a.test/ana@example.com
    if not is_url and text[0] in _BRACKETS.values:
        return False
    # A key in quotes and a method of a class: "id":7,"ana@example.com" and A::b{ana@a.test}
    if not user and before and before not in SPACE + "=,;(@":
        return False
    after_mark = _after_last(text, _BRACKETS)
    last = text[after_mark:]
    if is_url:
        # "https://a.test/a:b/c@d.test" and "http://web:80/users/ana@example.com". The server of
        # a database has no such path.
        scheme = full[max(0, start - 9) : start]
        is_server = scheme.endswith("://") and _OTHER_SCHEME(scheme) is None
        name = _LAST_PART.split(last)[-1]
        # of_urls() already filtered the login of the URL.
        return FILTERED not in text and (is_server or not _is_mailbox(name))
    if not _is_mailbox(last):
        return True
    # to:Ana<ana@example.com> and x:'ana@example.com'
    opening = text[after_mark - 1]
    if opening != "/" and after == _CLOSES.get(opening, opening):
        return False
    first = text[: next(i for i, char in enumerate(text) if char in _BRACKETS.values)]
    # "localhost:8080/users/ana@example.com", "app.php:12)ana@example.com" and
    # "10:30]ana@example.com"
    is_host_name = "." in user or _LOCAL_HOST(user) is not None
    is_port = is_host_name and is_digits(first) and len(first) <= _MAX_PORT_DIGITS
    is_time = is_digits(user) and is_digits(first[:1]) and len(first) <= _MAX_SECONDS
    return not (is_port or is_time or _LABEL(user))


def _is_list(text: str) -> bool:
    """True for "ana@example.com,eva": a list of addresses with no last host."""
    if not _has(text, _COMMAS):
        return False
    *addresses, last = text.replace(";", ",").split(",")
    if not _is_mailbox(last):
        return False
    for address in addresses:
        name, _, host = address.partition("@")
        if not _is_mailbox(name) or _HOST(host) is None:
            return False
    return True


def _is_password(user: str, text: str, is_server: bool) -> bool:
    """True when the text between a colon and the "@" of a host is not the name of an address."""
    if is_server:
        return True
    if (not user or _LABEL(user)) and _are_mailboxes(text, _COMMAS):
        return False
    if not _has(text, _MARKS):
        # "log:email=ana@example.com"
        name, sign, value = text.partition("=")
        is_name = sign and (_LABEL(name) or _NAME(name))
        return not is_name or not _is_mailbox(value)
    start = _after_last(text, _MARKS)
    before = text[: start - 1]
    last = text[start:]
    if "=" in last:
        # "status:active,owner=ana@example.com"
        name, _, value = last.partition("=")
        return _FIELD_NAME(name) is None or not _is_mailbox(value)
    # "10:30:55.123Z,ana@example.com" and "db.test:5432,ana@example.com"
    is_time = is_digits(user) and len(before) <= _MAX_SECONDS and _TIME(before) is not None
    is_port = "." in user and is_digits(before) and len(before) <= _MAX_PORT_DIGITS
    return not ((is_time or is_port) and _is_mailbox(last))


def _are_mailboxes(text: str, marks: Chars) -> bool:
    start = 0
    for index, char in enumerate(text):
        if char in marks.values:
            if not _is_mailbox(text[start:index]):
                return False
            start = index + 1
    return _is_mailbox(text[start:])


def _is_mailbox(text: str) -> bool:
    """True for a text that looks like the name of a mailbox.

    A text with upper case, lower case and digits looks like a password.
    """
    return _MAILBOX(text) is not None and not (
        any("A" <= char <= "Z" for char in text)
        and any("a" <= char <= "z" for char in text)
        and any("0" <= char <= "9" for char in text)
    )

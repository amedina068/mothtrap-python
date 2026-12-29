"""A text with the count of the work on it, and the changes of a text."""

from __future__ import annotations

import re
import time
from collections.abc import Callable

from mothtrap.serializer import TRUNCATED

FILTERED = "[Filtered]"

# How many times the searches can read a text. A usual text needs 5 or fewer.
_MAX_READS = 16
# The characters that the searches can read in each text, also in a short one.
_FREE = 1024


_LONG_NUMBER = re.compile(r"[0-9](?:[ \-]?[0-9]){12}").search
_NUMBERS = re.compile("[0-9]+").findall
_ENCODED_PARTS = re.compile(r"""%[^\s"'`<>&=;?#/]*""").findall

_Match = Callable[..., "re.Match[str] | None"]


class Chars:
    """A list of ASCII characters. With ``high``, it also has each character that is not ASCII."""

    __slots__ = ("high", "others", "run", "values")

    def __init__(self, values: str, high: bool = False) -> None:
        self.values = frozenset(values)
        self.high = high
        text = re.escape(values) + ("\x80-\U0010ffff" if high else "")
        self.run = re.compile(f"[{text}]*").match
        self.others = re.compile(f"[^{text}]*").match

    def has(self, char: str) -> bool:
        return char in self.values or (self.high and char >= "\x80")


LOWER = "abcdefghijklmnopqrstuvwxyz"
DIGITS = "0123456789"
ALNUM = LOWER + LOWER.upper() + DIGITS

SPACE = " \t\n\f\r"
SPACES = Chars(SPACE)
SLASHES = Chars("\\")
BLANKS = Chars(" ")
TABS = Chars(" \t")


def is_alnum(char: str) -> bool:
    """True for an ASCII letter or digit, and not for an empty text."""
    return char.isalnum() and char.isascii()


def is_digits(text: str) -> bool:
    return text.isdigit() and text.isascii()


# The rules start a search at each of these characters, so each one costs more.
_MARKS = (
    *(("@", 7), (":", 15), ("=", 15), ("%", 15), ("\\", 23), ('"', 6), ("'", 6), (".", 3)),
    *(("[", 12), ("]", 12), ("{", 12), ("}", 12), ("<", 12)),
)
_SHORT = 128
_SHORT_MARK = 15
_ANY_MARK = re.compile(
    r"[^\w\s,/\-]|\d{4}|token|secret|key|code|pass|auth|sk-|eyj|hook", re.ASCII | re.IGNORECASE
).findall
# The start of a token, and the names of secrets. The rules look at the text around each of them.
_NAMES = (
    *((name, 32) for name in ("token", "secret", "key", "code", "pass", "auth", "cookie")),
    *((name, 32) for name in ("eyj", "sk-", "basic", "private key", "$argon2")),
    *((name, 128) for name in ("hook", "discord", "telegram", ".com/")),
)
# The rules read each percent-encoded part again after the decoding.
_PART = 48
# A search for a card number starts at each group of digits.
_DIGITS = 16


def cost(text: str) -> int:
    """The work of the rules for a text, as a number of usual characters."""
    size = len(text)
    if size < _SHORT:
        # An event has many short texts, and a search for each mark costs more than the rules.
        return size + _SHORT_MARK * len(_ANY_MARK(text))
    size += sum(extra * text.count(mark) for mark, extra in _MARKS)
    lower = text.lower()
    size += sum(extra * lower.count(name) for name, extra in _NAMES)
    if _LONG_NUMBER(text):
        size += _DIGITS * len(_NUMBERS(text))
    if "%" in text:
        size += _PART * len(_ENCODED_PARTS(text))
    return size


class Source:
    """A text that counts what the searches read.

    A rule that starts a search at each key can read the same characters many times. So each
    search counts the characters that it reads. After too many characters, a search ends at
    once, and the rule puts [Filtered] in place of the rest of the text.
    """

    __slots__ = ("length", "limit", "read", "text")

    def __init__(self, text: str) -> None:
        self.text = text
        # The end of the part that the searches read.
        self.length = len(text)
        self.read = 0
        self.limit = self.length * _MAX_READS + _FREE

    def is_over(self) -> bool:
        """True when the searches read too much.

        The results of the last searches are then not correct, so the rule must not use them.
        """
        return self.read > self.limit

    def count(self, size: int) -> None:
        if size > 0:
            self.read += size

    def at(self, index: int) -> str:
        """The character at the index, or an empty text."""
        return self.text[index] if 0 <= index < self.length else ""

    def part(self, start: int, end: int) -> str:
        return self.text[start:end] if start >= 0 else ""

    def run(self, start: int, chars: Chars) -> int:
        """The number of characters from the start that are in the list."""
        return self._read(start, chars.run)

    def run_to(self, start: int, chars: Chars) -> int:
        """The number of characters from the start that are not in the list."""
        return self._read(start, chars.others)

    def _read(self, start: int, match: _Match) -> int:
        if start >= self.length:
            return 0
        if self.read > self.limit:
            return self.length - start
        found = match(self.text, start, self.length)
        size = found.end() - start if found else 0
        self.read += size
        return size

    def back(self, start: int, end: int, chars: Chars, inside: bool = True) -> int:
        """The number of characters before the end, and not before the start, in the list."""
        if self.read > self.limit or end <= start:
            return 0
        text = self.text
        values = chars.values
        high = chars.high
        index = end
        while index > start:
            char = text[index - 1]
            if (char in values or (high and char >= "\x80")) is not inside:
                break
            index -= 1
        self.read += end - index
        return end - index

    def find(self, start: int, end: int, chars: Chars) -> int | None:
        """The first index from the start, and before the end, with a character of the list."""
        end = min(end, self.length)
        if start > end or self.read > self.limit:
            return None
        found = chars.others(self.text, start, end)
        index = start if found is None else found.end()
        self.read += index - start
        return index if index < end else None

    def find_back(self, start: int, end: int, chars: Chars) -> int | None:
        """The last index before the end, and not before the start, with a character of the list."""
        back = self.back(start, end, chars, False)
        # A walk over adjacent quotes finds each one at a distance of 0. It counts the
        # character that it finds, or a long walk has no cost.
        self.read += 1
        return end - back - 1 if back < max(0, end - start) and self.read <= self.limit else None

    def skip_space(self, start: int) -> int:
        return start + self.run(start, SPACES)


class Budget:
    """The number of characters that the rules can read for all the texts of one event.

    The limit of Source is for one text. An event can have thousands of texts, and the app waits
    for the rules. After the limit, a text becomes [Truncated]. So no text goes out before the
    rules read it.

    The limit counts characters, so an event is the same on a fast and on a slow server. A limit
    of time comes second. It is the processor time of the thread, so a busy machine does not use
    it up.
    """

    __slots__ = ("_is_late", "_is_reading", "_limit", "_start", "_unchecked", "_used")

    # The characters for the data that the app gives.
    EVENT = 200_000
    # A client writes the data of the request. So this data has its own limits, and it cannot use
    # the limit of the app.
    REQUEST = 30_000
    BODY = 50_000
    # In seconds.
    SECONDS = 0.5
    # Each text and each key has a fixed cost.
    _EACH = 32
    # Short texts have a little more space, so a few long texts do not remove all the data after
    # them.
    _SHORT = 512
    _SHORT_SHARE = 1.125
    # The number of characters between two looks at the clock.
    _STEP = 4096

    def __init__(self, limit: int | None = None) -> None:
        self._limit = self.EVENT if limit is None else limit
        self._used = 0
        self._start = time.thread_time()
        self._unchecked = 0
        self._is_late = False
        # True while the rules read a text. They also call themselves for the parts of the text.
        self._is_reading = False

    def is_over(self) -> bool:
        return not self._has_space(0)

    def take(self, size: int) -> None:
        """Takes the characters of a key."""
        if not self._is_reading:
            self._used += size + self._EACH

    def read(self, text: str, rules: Callable[[], str]) -> str:
        """Applies the rules to a text. A text that does not fit becomes [Truncated]."""
        if self._is_reading:
            return rules()
        size = self._EACH + len(text)
        # Many texts can come after the limit, so the first look does not read the text.
        if self._has_space(size):
            size = cost(text) + self._EACH
        if not self._has_space(size):
            return TRUNCATED
        self._used += size
        self._unchecked += size
        self._is_reading = True
        try:
            return rules()
        finally:
            self._is_reading = False
            if self._unchecked >= self._STEP:
                self._unchecked = 0
                self._is_late = time.thread_time() - self._start > self.SECONDS

    def _has_space(self, size: int) -> bool:
        limit = self._limit * (self._SHORT_SHARE if size <= self._SHORT else 1)
        return not self._is_late and self._used + size <= limit


class Edits:
    """The new text after the rules. Each part that a rule does not replace stays."""

    __slots__ = ("copied", "output", "text")

    def __init__(self, text: str) -> None:
        self.text = text
        self.output: list[str] = []
        self.copied = 0

    def replace(self, start: int, end: int, new: str) -> None:
        if start > self.copied:
            self.output.append(self.text[self.copied : start])
        self.output.append(new)
        self.copied = end

    def finish(self) -> str:
        if not self.output:
            return self.text
        self.output.append(self.text[self.copied :])
        return "".join(self.output)

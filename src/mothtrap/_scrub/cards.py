"""The rule for card numbers.

A card number has the first digits and the length of a card brand, and a correct check digit.
One space or one hyphen can be between two digits. A card number starts and ends at the border
of a group of digits, so a long number stays. The digits of a UUID also stay.
"""

from __future__ import annotations

import re

from mothtrap._scrub.source import FILTERED, Edits, is_alnum

_DIGITS = frozenset("0123456789")
_LONGEST = 19
# The number of digits of an IMEI, the number of a phone.
_PHONE_DIGITS = 15
# The shortest group of digits in a card number that is only a part of a run. So "10 20 30" is
# not a part of a card number.
_SHORTEST_GROUP = 3

_FROM_13 = frozenset(range(13, 20))
_FROM_16 = frozenset(range(16, 20))
_DINERS = frozenset((14, 16, 17, 18, 19))
_ONLY_15 = frozenset((15,))
_ONLY_16 = frozenset((16,))
# The first 4 digits of the card brands: the first and the last number of a range, and the
# lengths.
_BRANDS = (
    # Visa.
    (4000, 4999, frozenset((13, 16, 18, 19))),
    # Mastercard.
    (5100, 5599, _ONLY_16),
    (2221, 2720, _ONLY_16),
    # American Express.
    (3400, 3499, _ONLY_15),
    (3700, 3799, _ONLY_15),
    # Diners Club.
    (3000, 3059, _DINERS),
    (3095, 3095, _DINERS),
    (3600, 3699, _DINERS),
    (3800, 3999, _DINERS),
    # JCB.
    (3528, 3589, _FROM_16),
    # Maestro, Elo, Verve, Carnet and RuPay.
    (5000, 5099, _FROM_13),
    (5600, 5899, _FROM_13),
    # Discover, UnionPay, Maestro, Hipercard, Carnet, RuPay and Troy.
    (6000, 6999, _FROM_13),
    # Mir, Carnet, RuPay and UnionPay.
    (2200, 2205, _FROM_16),
    (2869, 2869, _ONLY_16),
    (8100, 8199, _FROM_16),
    (8200, 8299, _ONLY_16),
    # T-Union.
    (3100, 3199, frozenset((19,))),
    # Uzcard, Belkart, mada, Napas, Troy, Humo and DinaCard.
    (8600, 8600, _ONLY_16),
    (9112, 9112, _ONLY_16),
    (9682, 9682, _ONLY_16),
    (9704, 9704, frozenset((16, 19))),
    (9792, 9792, _ONLY_16),
    (9860, 9860, _ONLY_16),
    (9891, 9891, _ONLY_16),
    # BC and Elcart.
    (9400, 9499, _ONLY_16),
)
# A UUID in group 1, or 13 to 19 digits.
_NUMBER = re.compile(
    "((?<![0-9A-Za-z])[0-9A-Fa-f]{8}-(?:[0-9A-Fa-f]{4}-){3}[0-9A-Fa-f]{12}(?![0-9A-Za-z]))"
    r"|[0-9](?:[ \-]?[0-9]){12,18}"
).sub
_NO_BRAND: frozenset[int] = frozenset()

_LONG_NUMBER = re.compile(r"[0-9](?:[ \-]?[0-9]){12}").search
# A UUID, or a group of digits.
_GROUP = re.compile(
    "((?<![0-9A-Za-z])[0-9A-Fa-f]{8}-(?:[0-9A-Fa-f]{4}-){3}[0-9A-Fa-f]{12}(?![0-9A-Za-z]))|[0-9]+"
).search


def filter_cards(text: str, is_phone: bool = False, of_user: bool = False) -> str:
    """Filters the card numbers.

    ``is_phone`` tells that the key of the text is "imei". Then a number of 15 digits stays.
    ``of_user`` tells that the text is in the user. Then a phone number with "+" stays.
    """
    # Most texts have no 13 digits in a row, so this check comes first.
    if _LONG_NUMBER(text) is None:
        return text
    edits = Edits(text)
    index = 0
    # True when no digit is before the group, or only one that is not a part of its run.
    starts_run = True
    while (group := _GROUP(text, index)) is not None:
        if group.group(1) is not None:
            index = group.end()
            continue
        index = group.start()
        end = _phone_end(text, index) if of_user and _is_phone_plus(text, index) else None
        if end is None:
            end = _card_end(text, index, starts_run, is_phone)
            if end is not None:
                edits.replace(index, end, FILTERED)
        if end is not None:
            index = end
            starts_run = True
        else:
            index = group.end()
            starts_run = _next_digit(text, index, False) is None
    return edits.finish()


def filter_all_cards(text: str) -> str:
    """Filters each number with 13 to 19 digits and a correct check digit.

    The server lets a number stay when no brand has its first digits, but version 0.5.0 of the
    SDK filtered it. No card number starts with 0, 1 or 20. A time in milliseconds starts with
    1, and a date such as 20261224 with 20.
    """
    return _NUMBER(_all_cards, filter_cards(text)) if _LONG_NUMBER(text) else text


def _all_cards(match: re.Match[str]) -> str:
    digits = match.group().replace(" ", "").replace("-", "")
    if match.group(1) or digits.startswith(("0", "1", "20")) or not _has_check_digit(digits):
        return match.group()
    return FILTERED


def _is_phone_plus(text: str, index: int) -> bool:
    """True when the digit is after the "+" of a phone number.

    A "+" after a letter, a digit or another "+" is a space of a query.
    """
    if index == 0 or text[index - 1] != "+":
        return False
    before = text[index - 2] if index > 1 else ""
    return not (is_alnum(before) or before == "+" or before > "\x7f")


def _phone_end(text: str, start: int) -> int | None:
    """The end of a phone number of 15 digits at most.

    None when the number is longer, or when a later group starts a card number.
    """
    end = start
    for count in range(_PHONE_DIGITS + 1):
        at = _next_digit(text, end, count == 0)
        if at is None:
            return end
        if count and at > end and _card_end(text, at, False, False) is not None:
            return None
        end = at + 1
    return None


def _card_end(text: str, start: int, starts_run: bool, is_phone: bool) -> int | None:
    """The end of the longest card number at the index. The search reads at most 20 digits."""
    number = ""
    end = start
    group = 0
    has_short_group = False
    card = None
    lengths = _NO_BRAND
    while (at := _next_digit(text, end, not number)) is not None:
        if at > end:
            has_short_group = has_short_group or group < _SHORTEST_GROUP
            if has_short_group and not starts_run:
                # No longer number can be a card number.
                break
            group = 0
        if len(number) == _LONGEST:
            break
        number += text[at]
        group += 1
        end = at + 1
        count = len(number)
        if count == 4:
            lengths = _lengths(int(number))
            if not lengths:
                return None
        if text[end : end + 1] in _DIGITS or (is_phone and count == _PHONE_DIGITS):
            continue
        is_run = starts_run and _next_digit(text, end, False) is None
        # The number of a parcel in the United States has 20 or 22 digits, and starts with 94.
        is_usual = not has_short_group and group >= _SHORTEST_GROUP and not number.startswith("94")
        if (is_run or is_usual) and count in lengths and _has_check_digit(number):
            card = end
    return card


def _lengths(first: int) -> frozenset[int]:
    for start, end, lengths in _BRANDS:
        if start <= first <= end:
            return lengths
    return _NO_BRAND


def _next_digit(text: str, index: int, is_first: bool) -> int | None:
    """The index of the next digit of a run. The first digit has no separator before it."""
    char = text[index : index + 1]
    if char in _DIGITS:
        return index
    if not is_first and char in (" ", "-") and text[index + 1 : index + 2] in _DIGITS:
        return index + 1
    return None


def _has_check_digit(digits: str) -> bool:
    total = 0
    for index, digit in enumerate(reversed(digits)):
        value = int(digit) * (index % 2 + 1)
        total += value - 9 if value > 9 else value
    return total % 10 == 0

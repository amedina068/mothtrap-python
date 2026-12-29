"""What a key with the rule UNCLEAR tells about its value.

The rules read the key one time, and then each item of a long list needs only these facts.
"""

from __future__ import annotations

import functools
import re
import unicodedata
from typing import Any

from mothtrap._scrub import jsontext, keys, logins
from mothtrap._scrub.secret import NO, RANDOM, UNCLEAR, YES, Secret
from mothtrap._scrub.source import is_digits
from mothtrap._scrub.usual import Usual
from mothtrap._scrub.usual import of as usual_of

# The names of the validation rules of Laravel, for example "required|min:8".
_VALIDATION_RULES = frozenset(
    (
        *("required", "required_if", "required_unless", "required_with", "required_without"),
        *("nullable", "sometimes", "present", "filled", "prohibited", "bail", "string"),
        *("integer", "numeric", "boolean", "array", "date", "json", "file", "digits"),
        *("digits_between", "min", "max", "size", "between", "confirmed", "same", "different"),
        *("regex", "in", "not_in", "exists", "unique", "email", "url", "uuid", "ulid", "alpha"),
        *("alpha_num", "alpha_dash", "lowercase", "uppercase", "starts_with", "ends_with"),
        "current_password",
    )
)
_STORES = frozenset(
    (
        *("array", "cache", "cookie", "cookies", "database", "db", "dynamodb", "file", "files"),
        *("memcached", "memory", "mongodb", "mysql", "postgres", "redis", "sqlite"),
    )
)
_CHECKS = frozenset(("pass", "fail", "unavailable", "unchecked"))
_FLAGS = frozenset(("0", "1", "yes", "no", "on", "off", "auto"))
_PLAIN = frozenset(("", "true", "false", "null"))
_NO_CASE = re.IGNORECASE | re.ASCII

# The names of an algorithm that have a digit.
_ALGORITHM = re.compile(
    r"argon2(?:i|d|id)?|pbkdf2(?:_sha256)?|md5|sha-?(?:1|256|384|512)|hs(?:256|384|512)"
    r"|rs(?:256|512)|es256|ed25519",
    _NO_CASE,
).fullmatch
# The end of the note in a list or an object that lost items.
_NOTE = re.compile(r"\[[0-9]+ more (?:items|keys)\]|\[Truncated\]").fullmatch
_ONE_TIME_CODE = re.compile("[0-9]{4,8}").fullmatch
_WORD = re.compile("[a-z]{1,14}").fullmatch
# "6m0s", "1.5s", "20ms" and "7 days"
_TIME = re.compile(
    "(?:[0-9.]{1,6} ?(?:ms|[smhdw]|seconds?|minutes?|hours?|days?)(?![a-z])){1,4}"
).fullmatch
_VERSION = re.compile(r"v?[0-9]{1,3}(?:\.[0-9]{1,3})*").fullmatch
_COLOR = re.compile("#(?:[0-9a-f]{3}|[0-9a-f]{6})", _NO_CASE).fullmatch
_CLASS = re.compile(r"[A-Za-z][A-Za-z0-9_]*(?:[.\\][A-Za-z][A-Za-z0-9_]*)+").fullmatch
_SECONDS = re.compile(r"1(?:[0-9]{9}|[0-9]{12}|[0-9]{15})(?:\.[0-9]+)?").fullmatch
_DATE = re.compile(r"[0-9]{4}-[0-9]{2}-[0-9]{2}(?:[T ][0-9T :.+\-ZUC]{0,29})?").fullmatch
_THREE_WORDS = re.compile(r"\S\s+\S+\s+\S", re.ASCII).search
_RULE_NAME = re.compile("[a-z_]+").fullmatch
_LETTER = re.compile("[A-Za-z]").search
_SMALL = re.compile("[a-z]").search
_CAPITAL = re.compile("[A-Z]").search
_DIGIT = re.compile("[0-9]").search
_SPACE = re.compile(r"\s", re.ASCII).search
_LONG_WORD = re.compile("[^_.]{14}").search
_COUNT = re.compile(r"-?[0-9.]{1,12}").fullmatch
_MARK = re.compile(r"<[A-Za-z_|/ ]{1,32}>|\[[A-Za-z_|/ ]{1,32}\]").fullmatch
_CHANGES = re.compile("[0-9](?=[^0-9])|[^0-9](?=[0-9])").findall
_KINDS = re.compile("[0-9](?=[^0-9])|[A-Z](?=[^A-Z])|[a-z](?=[^a-z])").findall
_LONG_PARTS = re.compile("[A-Za-z0-9]{16,}").findall
_PARTS = re.compile("[A-Za-z0-9]{6,}").findall
_WORDS = {
    least: re.compile(
        f"(?:[0-9]{{1,4}}|[a-z]{{{least},20}})(?:[_.](?:[0-9]{{1,4}}|[a-z]{{{least},20}}))*"
    ).fullmatch
    for least in (1, 3)
}
_TOKEN = re.compile(r"[A-Za-z0-9._~+/=|\-]{8,}").fullmatch
# "A" has one way to match, or "A_A_A_A!" takes a time that doubles with each letter.
_CAUSE = re.compile(
    r"(?:[A-Za-z][a-z]*|[A-Z]{2,})(?:[_\-.](?:[A-Za-z][a-z]*|[A-Z]{2,}))+"
).fullmatch


# A word with a small letter, a capital and a digit.
_TOKEN_LIKE = re.compile(r"[A-Za-z0-9_\-]{32,}").fullmatch
_UUID = re.compile("[0-9a-f]{8}-(?:[0-9a-f]{4}-){3}[0-9a-f]{12}", re.IGNORECASE).fullmatch
_RANDOM = re.compile(
    r"(?=[^a-z]*[a-z])(?=[^A-Z]*[A-Z])(?=[^0-9]*[0-9])[A-Za-z0-9_\-]{16,}", re.ASCII
).fullmatch

_CREDENTIAL = re.compile(r"[A-Za-z0-9._~+/=|:\-]{16,}", re.ASCII).fullmatch
# "uploads/aB3dE5fG7hJ9kL2mN4.jpg" is the name of a file.
_FILE = re.compile(r"\.(?=[0-9]*[a-z])[a-z0-9]{1,5}\Z").search


class Facts:
    __slots__ = (
        *("_has_state", "_in_input", "_in_messages", "_in_validation"),
        *("_is_code", "_is_holder", "_is_long", "_usual"),
    )

    def __init__(self, key: str, parent: str, has_state: bool = False) -> None:
        # The key is longer than each usual key, so its value is a secret.
        self._is_long = len(key) > keys.MAX_KEY
        if self._is_long:
            key = parent = ""
        # The object also has "state", as the answer of an OAuth server has.
        self._has_state = has_state
        self._usual = usual_of(key)
        self._in_validation = keys.is_under(key, parent, keys.VALIDATIONS)
        self._in_messages = keys.is_under(key, parent, keys.MESSAGES)
        self._is_code = keys.is_code(key)
        self._in_input = keys.is_input_name(parent)
        self._is_holder = keys.holder(key) is not None

    def is_secret_text(self, value: str) -> bool:
        """Tells if a text or a number is a secret."""
        if self._is_long:
            return True
        if self._in_validation and (
            is_message(value) or (self._in_messages and is_short_message(value))
        ):
            return False
        if self._usual is not None:
            return self._is_secret_usual(self._usual, value)
        if self._in_validation:
            return True
        if not self._is_code:
            return _is_token(value)
        if self._has_state:
            return True
        if self._in_input:
            return not _is_cause(value)
        # A code of one use, or a token.
        return _ONE_TIME_CODE(value) is not None or _is_token(value)

    def _is_secret_usual(self, usual: Usual, value: str) -> bool:
        if usual is Usual.ID:
            return False
        if usual in (Usual.COUNT, Usual.USAGE):
            return _COUNT(value) is None
        if usual is Usual.WORD:
            return not _is_usual_word(value)
        if usual is Usual.MARK:
            return not _is_mark(value) and not _is_usual_word(value)
        if usual is Usual.CHECK:
            return value not in _CHECKS
        if usual is Usual.TEXT:
            return _is_long_token(value)
        return not _has_form(usual, value)

    def is_secret_object(self) -> bool | None:
        """Tells if an object is a secret. None tells that the rules must read the object."""
        if self._is_long:
            return True
        if self._is_holder:
            # The rules read the fields of "session_store": {"driver": "redis"}.
            return False
        if self._usual is None:
            return self._in_input if self._is_code else self._in_validation
        if self._usual in (Usual.COUNT, Usual.WORD, Usual.MARK, Usual.CHECK):
            return True
        return False if self._usual in (Usual.ID, Usual.TEXT) else None

    def holds_secret(self, value: Any) -> bool:
        """Tells if a value is a secret. In a list, each item counts."""
        if value is None or isinstance(value, bool):
            return False
        if isinstance(value, str):
            return self.is_secret_text(value)
        if isinstance(value, (int, float)):
            return self.is_secret_text(jsontext.encode(value))
        if isinstance(value, list):
            # The list lost items, and one of them can be a secret.
            if value and self._usual is not Usual.ID and _is_note(value[-1]):
                return True
            return any(self.holds_secret(item) for item in value)
        if not isinstance(value, dict):
            return True
        found = self.is_secret_object()
        if found is not None:
            return found
        if _has_note(value):
            return True
        if self._usual is Usual.USAGE:
            return not _has_only_numbers(value)
        return not _has_fields(self._usual, value)


@functools.lru_cache(maxsize=1024)
def _keep(key: str, parent: str, has_state: bool) -> Facts:
    return Facts(key, parent, has_state)


def of(key: str, parent: str = "", has_state: bool = False) -> Facts:
    """The facts of a key. An app has the same keys in many events."""
    make = _keep if len(key) + len(parent) <= 100 else Facts
    return make(key, parent, has_state)


def is_token_like(part: str) -> bool:
    """True for a part of a path that is like a token.

    It has 32 or more characters of [A-Za-z0-9_-], a digit, and three or fewer "-" and "_", and
    is not a UUID. A shorter token stays.
    """
    return (
        len(part) >= 32
        and _TOKEN_LIKE(part) is not None
        and _DIGIT(part) is not None
        and part.count("-") + part.count("_") <= 3
        and _UUID(part) is None
    )


def is_random(value: Any) -> bool:
    """True for a text such as "Zq7Rk2Lm9Xp4Vt8B": one word that is not the name of a class.

    The word can have the marks of a credential, for example "4/0AX4XfWhzq9XkT2mVbR7". A hash with
    32 or more characters is also random. In a list and in a dict, each item counts.
    """
    if isinstance(value, dict):
        return any(is_random(item) for item in value.values())
    if isinstance(value, list):
        return any(is_random(item) for item in value)
    if not isinstance(value, str):
        return False
    if is_token_like(value) or (_RANDOM(value) is not None and _is_long_token(value)):
        return True
    if _CREDENTIAL(value) is None or _UUID(value) or _FILE(value):
        return False
    if value.endswith("="):
        # Only Base64 ends with "=". There, "+" and "/" are characters of the word.
        value = value.replace("+", "").replace("/", "")
    return any(_RANDOM(part) and _is_long_token(part) for part in _LONG_PARTS(value))


def is_random_field(key: str, value: Any) -> bool:
    """Tells if the value of a key with the rule RANDOM is a secret.

    In the object of a session, the rules read each field, so only a text or a list of texts
    counts there.
    """
    if not keys.is_code_or_key(key):
        items = value if isinstance(value, list) else [value]
        value = [item for item in items if isinstance(item, str)]
    return is_random(value)


def is_secret_part(name: str, before: str, value: str, rule: Secret) -> bool:
    """Tells if the value of a parameter of a route is a secret.

    ``before`` is the part of the path before it.
    """
    if rule is NO or rule is RANDOM:
        return False
    if rule is UNCLEAR:
        return of(name, before).is_secret_text(value)
    exact = keys.exact(name)
    is_id = is_digits(value)
    if rule is YES:
        # "/pins/44" is a pin on a map, and "/unlock/4821" is a secret.
        return exact != "pin" or before.lower() != "pins" or not is_id
    if is_id and exact in ("session", "key"):
        # The id of a record: "/courses/12/sessions/88".
        return False
    return exact != "key" or not _is_words(value)


def _is_note(value: Any) -> bool:
    return isinstance(value, str) and _NOTE(value) is not None


def _has_note(value: Any) -> bool:
    items = value.values() if isinstance(value, dict) else value
    return isinstance(value, (dict, list)) and any(
        _is_note(item) or _has_note(item) for item in items
    )


def _has_only_numbers(value: Any) -> bool:
    if isinstance(value, dict):
        return all(_has_only_numbers(item) for item in value.values())
    return value is None or (isinstance(value, (int, float)) and not isinstance(value, bool))


def _has_fields(form: Usual | None, value: Any) -> bool:
    """True for an object with only small numbers, usual words and values of this form.

    For example: "password_policy": {"min": 8}.
    """
    if form is None:
        return False
    if value is None or isinstance(value, (bool, float)):
        return True
    if isinstance(value, int):
        return abs(value) < 1000
    if isinstance(value, str):
        return _has_form(form, value) or _has_form(Usual.CLASS, value)
    items = value.values() if isinstance(value, dict) else value
    return all(_has_fields(form, item) for item in items)


def _has_form(form: Usual, value: str) -> bool:
    if value in _PLAIN:
        return True
    is_word = _WORD(value) is not None
    if form is Usual.FLAG:
        return value in _FLAGS
    if form is Usual.NUMBER:
        return _COUNT(value) is not None
    if form is Usual.DATE:
        return _is_date(value)
    if form is Usual.TIME:
        return _COUNT(value) is not None or _is_date(value) or _TIME(value) is not None
    if form is Usual.ALGORITHM:
        return is_word or _ALGORITHM(value) is not None
    if form is Usual.STORE:
        return value in _STORES or _is_class(value)
    if form is Usual.CLASS:
        return is_word or _is_class(value)
    if form is Usual.PATH:
        return value[0] in "/~." and value.count("/") > 1 and _is_readable(value)
    if form is Usual.HOST:
        return logins.is_host(value.lstrip("."))
    if form is Usual.VERSION:
        return _VERSION(value) is not None
    if form is Usual.COLOR:
        return is_word or _COLOR(value) is not None
    if form is Usual.LABEL:
        words = value.split(" ")
        return is_word or (len(words) > 1 and _is_sentence(words))
    if form is Usual.SENTENCE:
        return is_message(value) or is_short_message(value)
    return is_word


def _is_sentence(words: list[str]) -> bool:
    """True for words with only letters, and a capital at the start."""
    return all(word.isalpha() for word in words) and unicodedata.category(words[0][0]) == "Lu"


def _is_readable(value: str) -> bool:
    """True for a text with no white space and no random part."""
    return _SPACE(value) is None and not _is_long_token(value)


def _is_class(value: str) -> bool:
    """True for the name of a class with its module: "accounts.User"."""
    return _CLASS(value) is not None and _is_readable(value)


def _is_date(value: str) -> bool:
    """True for "2026-12-24", also with a time, and for the time since 1970."""
    return _SECONDS(value) is not None or _DATE(value) is not None


def is_message(value: str) -> bool:
    """True for the message or the rule of a validation.

    It is a text with 3 or more words, or "required|min:8".
    """
    if _THREE_WORDS(value):
        return not _is_long_token(value)
    return _is_validation_rule(value)


def _is_validation_rule(value: str) -> bool:
    is_known = False
    for rule in value.split("|"):
        name, _, options = rule.partition(":")
        if _RULE_NAME(name) is None:
            return False
        if not options.startswith("/") if name == "regex" else _has_mixed_option(options):
            return False
        is_known = is_known or name in _VALIDATION_RULES
    return is_known


def _has_mixed_option(options: str) -> bool:
    """ "min:8" and "same:new_password" have no letter and digit in one option.

    "in:Verano2026!" has.
    """
    return any(_DIGIT(option) and _LETTER(option) for option in options.split(","))


def is_short_message(value: str) -> bool:
    """True for a message of two words: "Too short" and "Session expired.".

    A text with a digit or a symbol can be a password.
    """
    words = value.removesuffix(".").split(" ")
    return len(words) == 2 and _is_sentence(words) and not _is_long_token(value)


def _is_usual_word(value: str) -> bool:
    """True for one or more usual words: "LOGIN" and "form_login".

    A random text has a digit or a long word.
    """
    return _is_words(value) and not _DIGIT(value) and not _LONG_WORD(keys.split(value))


def _is_mark(value: str) -> bool:
    """True for a mark in the text of a language model: "<|endoftext|>", "</s>" and "[PAD]"."""
    return _MARK(value) is not None and not _is_long_token(value)


def _is_long_token(value: str) -> bool:
    """True for a text that has a long part with letters and digits in no order.

    The name of a class, for example "PBKDF2SHA1PasswordHasher", and a UUID do not have one.
    """
    for part in _LONG_PARTS(value):
        # In random text, small letters, capitals and digits change at each second character.
        changes = len(_CHANGES(part))
        if changes >= (5 if len(part) < 32 else 3) or len(_KINDS(part)) * 5 >= len(part) * 2:
            return True
    return False


def _is_words(value: str) -> bool:
    """True for a name that a person wrote: "site_name", "siteName" and "blue-mug-2"."""
    if len(value) > keys.MAX_PARENT or not _LETTER(value):
        return False
    # Random letters have capitals in no order, so their words are short.
    least = 3 if _SMALL(value) and _CAPITAL(value) else 1
    return _WORDS[least](keys.split(value)) is not None


def _is_token(value: str) -> bool:
    """True for the form of a token.

    It has no white space, and letters and digits in no order. A word with a number, for
    example "E1001" or "v1beta1", is not a token.
    """
    if not (_TOKEN(value) and _DIGIT(value) and _LETTER(value)):
        return False
    return any(len(_CHANGES(part)) >= 3 for part in _PARTS(value))


def _is_cause(value: str) -> bool:
    """True for the cause of an error: "card_declined" and "E_TIMEOUT"."""
    return len(value) <= keys.MAX_PARENT and _CAUSE(value) is not None

"""The key rules: which key has a secret."""

from __future__ import annotations

import functools
import re
from collections.abc import Callable
from typing import Any, TypeVar

from mothtrap._scrub import usual
from mothtrap._scrub.secret import COMMON, NO, NOT_OBJECT, RANDOM, UNCLEAR, YES, Secret
from mothtrap._scrub.source import is_digits

_F = TypeVar("_F", bound=Callable[..., Any])

# The rules do not read a longer parent. No usual parent is longer.
MAX_PARENT = 64
# The longest key that can have a usual name. The value of a longer secret name is a secret.
MAX_KEY = 256
# The caches do not keep a longer key: it is not a key of the app.
_MAX_CACHED = 100

# A key that contains one of these words is sensitive. The key is in the form of normal() or
# split().
#
# "ssn" and "dsn" are also in usual names such as "className" and "goods_name". There, a vowel
# comes after them, because the next word starts with "n". So they match at the start of a
# part, and before "url", "enc", "id" and all that is not a vowel.
_WORDS = re.compile(
    r"password|passwd|pwd|passphrase|passcode|contrase|secret|token|auth|credential|cookie"
    r"|session|sessid|csrf|xsrf|jwt|bearer|signature|cvv"
    r"|(?:api|access|private|encryption|license)_?key"
    r"|(?:access|security|verification)_?code|recovery_?code|otpcode|credit_?card|card_?number"
    r"|(?:^|[^a-z0-9])[sd]sn|[sd]sn(?:url|enc|id|[^aeiou]|\Z)"
)
# Each sensitive key has one of these texts, so a key with none of them needs no more work.
_HINT = re.compile(
    "pass|pwd|contrase|secret|token|auth|cred|cookie|sess|csrf|xsrf|jwt|bearer|sig|dsn|cv[vc]"
    "|ssn|key|code|clave|card|otp|pin|sid|number|nip|clabe|totp",
    re.IGNORECASE | re.ASCII,
)
# Short words. They match only a whole part of the key: "otp_code", and not "footprint".
_PART_WORDS = frozenset(("sig", "otp", "pin", "sid", "cvc", "cvcs", "ccnumber"))
# They match only the last part of the key: "db_pass", and not "pass_rate" or "boarding_pass".
_LAST_PART_WORDS = frozenset(("pass", "dbpass"))
# They match only the whole key or its last part after ".", "[" or "]": "user[code]", and not
# "status_code".
_COMMON_WORDS = frozenset(("code", "key", "clave"))
# The words of a password or a token. The other words are also usual words before a colon, so
# the rule for "key: value" with no quotes uses only these words and the words of the app.
_STRONG_WORDS = (
    *("password", "passwd", "pwd", "passphrase", "secret", "token", "api_key", "apikey"),
    *("access_key", "accesskey", "private_key", "privatekey", "encryption_key"),
    *("encryptionkey", "credential"),
)
# The words of a password. A password can have each character, and a token cannot.
_PASSWORD_WORDS = re.compile("password|passwd|pwd|passphrase|passcode|contrase|secret|credential")
_MORE_WORDS = re.compile(
    "(?:backup|recovery|verification|mfa|2_?fa|two_?factor|one_?time|login|sms)_?code"
)
_MORE_PART_WORDS = frozenset(("nip", "clabe", "totp"))
_SESSION_WORDS = frozenset(
    (
        *("senha", "mdp", "llave", "firma", "private", "signing", "seed", "mnemonic", "salt"),
        *("reset", "magic", "codes", "backup", "ticket", "nonce", "remember", "rememberme"),
        *("pat", "verifier", "assertion", "hmac", "recovery", "answer"),
    )
)
# The last word of the name of an object with the messages or the rules of a validation. In it,
# a sentence under "password" tells about the password.
VALIDATIONS = frozenset(("errors", "rules", "messages", "validation", "failed"))
# The names of VALIDATIONS with messages. There, a sentence can have two words.
MESSAGES = frozenset(("errors", "messages", "validation"))
# The fields of an object "session" or "auth" that hold the secret.
_HOLDER_FIELDS = frozenset(("value", "hash", "data", "payload", "basic", "digest"))
_ID = frozenset(("id", "ids"))
_HOLDERS = {
    "session": "session",
    "auth": "auth",
    "sessionstore": "session",
    "session_store": "session",
    "authstore": "auth",
    "auth_store": "auth",
}
# The names of an object with the parameters of a query or of a form.
_INPUT_PARENTS = frozenset(
    (
        *("query", "query_string", "querystring", "query_params", "search_params", "url_params"),
        *("form", "form_data", "post_data", "request_body", "_get", "_post", "_request"),
    )
)
# The names of an object with the data of a request or of an answer. There, the value of "code"
# tells if it is a code of one use.
_REQUEST_PARENTS = frozenset(("post", "get", "input", "params", "payload", "body"))
# The last word of the name of an object with an answer or an error. In it, each "code" is a
# cause.
_ANSWERS = frozenset(("response", "responses", "error", "errors", "exception", "exceptions"))
_REQUESTS = frozenset(("request", "req", "config"))
_TOKEN_PARENTS = frozenset(("token", "tokens", "jwt", "jwts", "oauth", "credentials"))
_TOKEN_FIELDS = frozenset(("access", "refresh"))

# The usual words that contain a word of the rules: "author" but not "authorize", "authentic"
# but not "authenticated", "possession", and a number of tokens or of session minutes. The
# other parts of the key still obey the rules, for example "author_token", "authorssn" and
# "authorspin".
_USUAL_WORDS = (
    r"author(?!_?i[sz])(?:(?:ship|ity|ing|ed|s)"
    r"(?=(?:sig|otp|pin|sid|cvcs?|ccnumber|pass|dbpass)?(?![a-z])|cc_number))?"
    r"|(?:token|session)(?:s|(?!s))(?:_|(?!_))(?:count|limit|lifetime|minutes|seconds)(?=\]|\Z)"
    r"|authentic(?!a)|possession"
)
# Only the form of split() shows where a word ends: "secretaryName" stays, and "secretaryname"
# does not.
_SECRETARY = "secretar(?:y|ies|iats|iat|ias|ia|ios|io)"
_USUAL_IN_NORMAL = re.compile(f"{_USUAL_WORDS}|assess(?=id)|{_SECRETARY}")
_USUAL_IN_SPLIT = re.compile(f"{_USUAL_WORDS}|(?<![a-z])assess(?=id)|{_SECRETARY}(?![a-z])")

_NO_CAPITAL = re.compile("[^A-Z]*").fullmatch
_BORDER = re.compile("(?<=[a-z0-9])(?=[A-Z])")
_ACRONYM_BORDER = re.compile("(?<=[a-z0-9])(?=[A-Z])|(?<=[A-Z])(?=[A-Z][a-z])")
_SHORT_NAME = re.compile("(?<![A-Za-z])[a-z][A-Z]+[a-z]*(?![A-Za-z])")
# "piN" and "clavE", and the plural in "userOTPs".
_OTHER_CASE = re.compile(
    "(?<![A-Za-z])((?i:sig|otp|pin|sid|pass|clave|code|key))(?![A-Za-z])"
    "|(?<![A-Z])(SIG|OTP|PIN|SID)s(?![a-z])"
)
_WORD = re.compile("[a-z]+")
_CODE_USUAL = re.compile(
    r"(?<![a-z])(?:countr(?:y|ies)|currenc(?:y|ies)|postal|zip|errors?|status|exception)\Z"
)
_KEY_USUAL = re.compile(r"(?<![a-z])(?:sort|cache)\Z")
_CODE_OR_KEY = re.compile(r"(?:code|key)[^a-z0-9]*\Z", re.IGNORECASE | re.ASCII)
_CODE = re.compile(r"code[^a-z0-9]*\Z", re.IGNORECASE | re.ASCII)
_SHA1 = re.compile(r"_[0-9a-fA-F]{40}\Z")
_IMEI = re.compile("(?<![a-z])imei(?![a-z])")
_FORMS = str.maketrans("- ", "__")
_NO_MARKS = str.maketrans("", "", "-_ ")
_PARTS = str.maketrans(".[]", "___")
_DOTS = str.maketrans("[]", "..")
_PARENT_DOTS = str.maketrans("[]$", "...")


def _cached(function: _F) -> _F:
    """Keeps the result for the usual names. An app has the same keys in many events."""
    keep = functools.lru_cache(maxsize=2048)(function)

    @functools.wraps(function)
    def call(name: str, *args: Any) -> Any:
        return keep(name, *args) if len(name) <= _MAX_CACHED else function(name, *args)

    return call  # type: ignore[return-value]


def normal(key: str) -> str:
    """The form of a key for the words: lowercase, with "_" for each "-" and each space."""
    return key.lower().translate(_FORMS)


def exact(key: str) -> str:
    """The form of a key for the option scrub_allow.

    So "authProvider" and "auth-provider" are one name.
    """
    return key.lower().translate(_NO_MARKS)


@_cached
def split(key: str, acronyms: bool = True) -> str:
    """normal() with "_" between the words of a camel case key. So "dbPass" is "db_pass".

    With ``acronyms``, "DBPass" is also "db_pass", but "CVCs" is "cv_cs", so a rule must read
    the two forms.
    """
    if _NO_CAPITAL(key):
        return normal(key)
    return normal((_ACRONYM_BORDER if acronyms else _BORDER).sub("_", key))


def has_word(key: str, words: tuple[str, ...]) -> bool:
    """True when the key contains one of the words of the app."""
    if not words:
        return False
    forms = (normal(key), split(key))
    return any(word in form for word in words for form in forms)


def is_hinted(key: str) -> bool:
    """True when a part of the key can be a word of the rules, such as "author" or "token_count"."""
    return _HINT.search(key) is not None


def rule(key: str, parent: str, is_input: bool) -> Secret:
    """The default rule for a key. ``parent`` is the key of the object that has this key.

    ``is_input`` tells that the key is a parameter, a header or a part of a body. There, "code"
    can be a code of one use. In the data that the app writes, it is often the cause of an
    error.
    """
    if len(parent) > MAX_PARENT:
        parent = ""
    holds = holder(parent) if parent else None
    if holds is not None:
        if is_digits(key):
            # "auth": {"0": "ana", "1": "hunter2"} is a list.
            return YES
        name = only_word(key).lower()
        if name in _HOLDER_FIELDS or (holds == "session" and name == "id"):
            return NOT_OBJECT
    has_hint = is_hinted(key)
    found = _default_rule(key, parent) if has_hint else NO
    if has_hint and found is not YES and _has_more_word(key):
        found = YES
    if found is YES:
        if len(key) > MAX_KEY:
            return found
        if is_under(key, parent, VALIDATIONS) or usual.of(key) is not None:
            return UNCLEAR
        return NOT_OBJECT if holder(key) is not None else found
    if found is COMMON and is_code_or_key(key):
        return _code_rule(key, parent, is_input)
    if found is NO and parent and _is_token_field(key, parent):
        return UNCLEAR
    return found


def _code_rule(key: str, parent: str, is_input: bool) -> Secret:
    name = _with_parent(key, parent)
    if name is not None and is_secret(name):
        return YES
    if is_input:
        return COMMON
    if is_code(key) and is_request(parent):
        return UNCLEAR
    return COMMON if is_input_name(parent) else RANDOM


def _is_token_field(key: str, parent: str) -> bool:
    """True for "access" and "refresh" in an object with tokens."""
    return only_word(key).lower() in _TOKEN_FIELDS and (
        holder(parent) is not None or ends_with_word(parent, _TOKEN_PARENTS)
    )


def _default_rule(key: str, parent: str) -> Secret:
    found = _words_rule(normal(key), split(key))
    if found is NO and not _NO_CAPITAL(key):
        # "CVCs" is one word, and "sID" and "pIN" are also one word.
        found = _words_rule("", split(key, False))
        if found is NO:
            short = _SHORT_NAME.sub(lambda match: match.group().lower(), key)
            found = _words_rule("", split(short))
        if found is NO:
            other = _OTHER_CASE.sub(lambda match: f"_{(match[1] or match[2]).lower()}", key)
            found = _words_rule("", split(other))
    return NO if found is COMMON and _is_usual_in(parent, normal(key)) else found


def _words_rule(normal_key: str, split_key: str) -> Secret:
    """The rule for the two forms of a key."""
    normal_key = _USUAL_IN_NORMAL.sub("_", normal_key)
    split_key = _USUAL_IN_SPLIT.sub("_", split_key)
    if _WORDS.search(normal_key) or _WORDS.search(split_key):
        return YES
    before = last = ""
    for part in split_key.translate(_PARTS).split("_"):
        word = only_word(part).rstrip("0123456789")
        if not word:
            continue
        one = word[:-1] if word.endswith("s") else word
        if (
            word in _PART_WORDS
            or (last == "pass" and one in ("code", "word", "phrase"))
            or (last == "cc" and one == "number")
        ):
            return YES
        before, last = last, word
    if last in _LAST_PART_WORDS and not (last == "pass" and before == "boarding"):
        return YES
    found = _names(split_key)
    if not found or found[0] not in _COMMON_WORDS:
        return NO
    return NO if _is_usual_in(found[1] if len(found) > 1 else "", found[0]) else COMMON


def _names(key: str) -> list[str]:
    """The parts of a key between ".", "[" and "]", with the last one first."""
    parts = (only_word(part) for part in reversed(key.translate(_DOTS).split(".")))
    return [part for part in parts if part]


def only_word(part: str) -> str:
    """The part of a key with no symbol around it: "$pin" is "pin"."""
    if part.isalnum() or not part:
        return part
    start = 0
    while start < len(part) and not part[start].isalnum():
        start += 1
    return without_end(part[start:])


def without_end(key: str) -> str:
    """The key with no symbol at its end."""
    end = len(key)
    while end and not key[end - 1].isalnum():
        end -= 1
    return key[:end]


def _is_usual_in(parent: str, name: str) -> bool:
    """True when "code" or "key" is usual in this parent.

    For example, "code" is usual in "country", in "errors" and in "paymentError".
    """
    if not parent or len(parent) > MAX_PARENT or name not in ("code", "key"):
        return False
    pattern = _CODE_USUAL if name == "code" else _KEY_USUAL
    return pattern.search(split(parent)) is not None


def _has_more_word(key: str) -> bool:
    form = split(key)
    return _MORE_WORDS.search(form) is not None or any(
        only_word(part).rstrip("0123456789") in _MORE_PART_WORDS
        for part in form.translate(_PARTS).split("_")
    )


@_cached
def is_secret(name: str) -> bool:
    """True when the full name is a secret name."""
    return _HINT.search(name) is not None and (
        _default_rule(name, "") is YES or _has_more_word(name)
    )


@_cached
def holder(name: str) -> str | None:
    """ "session" or "auth" when the full name is one of them, or a store of one of them.

    The rules read the fields of such an object.
    """
    return _HOLDERS.get(only_word(name).lower())


def is_session_secret(key: str) -> bool:
    """True for a name that holds a secret in a session."""
    # Laravel writes "remember_web_" and a SHA-1.
    name = _without_other_end(_SHA1.sub("", key[-MAX_PARENT:]))
    for word in ("me", "web"):
        if ends_with_word(name, frozenset((word,))):
            # "remember_me" and "rememberMe"
            return ends_with_word(name[: -len(word)], frozenset(("remember",)))
    return ends_with_word(name, _SESSION_WORDS)


def _without_other_end(name: str) -> str:
    end = len(name)
    while end and not (name[end - 1].isascii() and name[end - 1].isalpha()):
        end -= 1
    return name[:end]


@_cached
def answers(name: str) -> bool | None:
    """Tells if the object with this name is in an answer. None: the name does not change it."""
    if ends_with_word(name, _ANSWERS):
        return True
    return False if ends_with_word(name, _REQUESTS) else None


def ends_with_word(name: str, words: frozenset[str]) -> bool:
    """True when the last word of the name is one of the words: "response" in "apiResponse"."""
    if not name or len(name) > MAX_PARENT:
        return False
    found = _WORD.findall(split(name))
    return bool(found) and found[-1] in words


def is_under(key: str, parent: str, names: frozenset[str]) -> bool:
    """True for a key in an object with one of the names.

    For example: "password" and "password.required" in "errors", and "errors.password".
    """
    if ends_with_word(parent, names):
        return True
    parts = [part for part in key.translate(_DOTS).split(".") if part]
    return len(parts) > 1 and ends_with_word(parts[-2], names)


@_cached
def is_code_or_key(key: str) -> bool:
    """True for the names "code" and "key", also as the last part of a key."""
    return _CODE_OR_KEY.search(key) is not None and _last_name(key) in ("code", "key")


@_cached
def is_code(key: str) -> bool:
    return _CODE.search(key) is not None and _last_name(key) == "code"


def is_id(key: str) -> bool:
    """True for the name of an id, for example "payment_intent_id" and "orderId"."""
    return ends_with_word(key, _ID)


def _last_name(key: str) -> str:
    found = _names(key)
    return found[0].lower() if found else ""


def _with_parent(key: str, parent: str) -> str | None:
    """The name of the parent and the last part of the key.

    It is "api_key" for "key" in "api", and for "api.key".
    """
    found = _names(key)
    outer = found[1:2] or _names(parent)[:1]
    if not found or not outer or len(outer[0]) > MAX_PARENT:
        return None
    return f"{outer[0]}_{found[0]}"


@_cached
def is_input_name(parent: str) -> bool:
    """True for the name of an object with the parameters of a query or a form."""
    name = _parent_name(parent)
    return name in _INPUT_PARENTS or name.endswith("_query")


@_cached
def is_request(parent: str) -> bool:
    """True for the name of an object with the data of a request."""
    return is_input_name(parent) or _parent_name(parent) in _REQUEST_PARENTS


def _parent_name(parent: str) -> str:
    """The last part of the name of an object: "body" in "request.body"."""
    if not parent or len(parent) > MAX_PARENT:
        return ""
    return without_end(split(parent)).translate(_PARENT_DOTS).rpartition(".")[2]


@_cached
def is_phone_id(name: str) -> bool:
    """True for the name of the number of a phone. It can pass the check of a card."""
    return len(name) <= MAX_PARENT and _IMEI.search(split(name)) is not None


def is_strong(key: str, words: tuple[str, ...]) -> bool:
    """True when the key ends with a word of _STRONG_WORDS or of the app."""
    form = normal(key)
    ends = (*_STRONG_WORDS, *words)
    return form.endswith(ends) or (form.endswith("s") and form[:-1].endswith(ends))


def has_strong(key: str, words: tuple[str, ...]) -> bool:
    """True when the key contains a word of _STRONG_WORDS or of the app."""
    form = normal(key)
    return any(word in form for word in (*_STRONG_WORDS, *words))


@_cached
def is_password(key: str) -> bool:
    """True for the name of a password."""
    return _PASSWORD_WORDS.search(normal(key)) is not None or ends_with_word(key, _LAST_PART_WORDS)


def is_index(key: str) -> bool:
    """True for the name of an item of a list: "0" and "12"."""
    return not key or is_digits(key)

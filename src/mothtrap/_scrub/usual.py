"""What a usual name tells about its value.

"token_type" and "password_length" have a word of the rules, and they hold no secret.
"""

from __future__ import annotations

import enum
import re

from mothtrap._scrub import keys


class Usual(enum.Enum):
    # A number of tokens. All other values are secrets.
    COUNT = enum.auto()
    # A number or an object of numbers.
    USAGE = enum.auto()
    # A usual word.
    WORD = enum.auto()
    # A mark such as <s>, or a usual word.
    MARK = enum.auto()
    # The id of a record. It can be random.
    ID = enum.auto()
    # The answer to a check of a card.
    CHECK = enum.auto()
    # A text that is not random.
    TEXT = enum.auto()

    # The key tells about a password. A person selects a password, so it does not look random.
    # The value stays only when it has the form that the end of the name tells.
    FLAG = enum.auto()  # password_enabled: 1
    NUMBER = enum.auto()  # password_attempts: 3
    DATE = enum.auto()  # password_updated_at: 2026-12-24
    TIME = enum.auto()  # token_ttl: 1h
    KIND = enum.auto()  # password_type: bcrypt
    ALGORITHM = enum.auto()  # password_algorithm: argon2id
    STORE = enum.auto()  # session_store: redis
    CLASS = enum.auto()  # password_hashers: ["app.auth.Hasher"]
    PATH = enum.auto()  # password_path: /run/secrets/db
    HOST = enum.auto()  # password_domain: auth.example.com
    VERSION = enum.auto()  # password_version: 3
    COLOR = enum.auto()  # pin_color: #ff0000
    LABEL = enum.auto()  # password_label: Your password
    SENTENCE = enum.auto()  # password_error: The password is too short.


# The ends of a name that tells about a secret and holds none, and the form of their values.
_ENDS = {
    "_type": Usual.KIND,
    "_provider": Usual.KIND,
    "_status": Usual.KIND,
    "_enabled": Usual.FLAG,
    "_app": Usual.KIND,
    "_method": Usual.KIND,
    "_count": Usual.NUMBER,
    "_at": Usual.DATE,
    "_expires_in": Usual.NUMBER,
    "_driver": Usual.KIND,
    "_guard": Usual.KIND,
    "_guards": Usual.KIND,
    "_model": Usual.CLASS,
    "_engine": Usual.CLASS,
    "_backend": Usual.CLASS,
    "_backends": Usual.CLASS,
    "_path": Usual.PATH,
    "_policy": Usual.KIND,
    "_timeout": Usual.NUMBER,
    "_age": Usual.NUMBER,
    "_domain": Usual.HOST,
    "_expires": Usual.DATE,
    "_attempts": Usual.NUMBER,
    "_origins": Usual.KIND,
    "_hashers": Usual.CLASS,
    "_validators": Usual.CLASS,
    "_version": Usual.VERSION,
    "_balance": Usual.NUMBER,
    "_color": Usual.COLOR,
    "_position": Usual.KIND,
    "_label": Usual.LABEL,
    "_header_name": Usual.KIND,
    "_cookie_name": Usual.KIND,
    "_defaults": Usual.KIND,
    "_generator": Usual.CLASS,
    "_mode": Usual.KIND,
    "_source": Usual.KIND,
    "_strength": Usual.KIND,
    "_error": Usual.SENTENCE,
    "_secure": Usual.FLAG,
    "_length": Usual.NUMBER,
    "_ttl": Usual.TIME,
    "_expiration": Usual.TIME,
    "_algorithm": Usual.ALGORITHM,
    "_store": Usual.STORE,
}
# The ends with a value of one form after each name, for example "token_ttl".
_FORM_ENDS = ("_secure", "_length", "_ttl", "_expiration", "_algorithm", "_store")
_IDS = frozenset(
    (
        *("auth_id", "auth_user_id", "tokenable_id", "token_id", "pin_id"),
        *("account_sid", "message_sid", "call_sid"),
    )
)
_TEXTS = frozenset(
    (
        *("token_name", "secret_name", "token_url", "auth_url", "authorization_url"),
        *("tokenizer", "stop_token"),
    )
)
# The words before "_app" in the name of an app. "password_app" is a password.
_APP = re.compile(r"(?:^|_)(?:auth|oauth2?|session|authentication|authorization)_app\Z")
# The name of a value that a person selects or types: a password, a PIN or a code of one use.
_SELECTED = re.compile(
    r"password|passwd|pwd|passphrase|passcode|contrase|secret|cvv|cvc|code(?:_|\Z)"
    r"|(?:^|_)(?:pass|dbpass|pin|otp|totp|nip|clave|senha|mdp)[0-9]*(?:_|\Z)"
)
_TOKENS = re.compile(r"(?:^|_)tokens(?:_|\Z)")
_RESET = re.compile(r"(?:^|_)reset(?:_|\Z)")


def of(key: str) -> Usual | None:
    """None for a name that can hold a secret."""
    name = keys.without_end(keys.split(key))
    kind = _of_name(name)
    if kind is None and "." in name and "[" not in name and "]" not in name:
        # "session.timeout" is "session_timeout". The dot is not a part of the names of an id.
        kind = _of_name(name.replace(".", "_"))
        return None if kind is Usual.ID else kind
    return kind


def _of_name(name: str) -> Usual | None:
    start = max(name.rfind(mark) for mark in ".[]") + 1
    kind = _kind(name[start:])
    # "password[login_type]" is a part of a password.
    return None if kind is None or (start and keys.is_secret(name[:start])) else kind


def _kind(name: str) -> Usual | None:
    is_selected = _SELECTED.search(name) is not None
    if name == "cvc_check":
        return Usual.CHECK
    if name.endswith(("_usage", "_tokens_details")) and name not in ("_usage", "_tokens_details"):
        return Usual.USAGE
    # The full name "tokens" is a list of tokens.
    if name != "tokens" and _TOKENS.search(name) and (not is_selected or name.endswith("_tokens")):
        return Usual.TIME if not is_selected and _RESET.search(name) else Usual.COUNT
    if name in ("eos_token", "bos_token", "pad_token"):
        return Usual.MARK
    if name in ("authenticator", "authenticators"):
        return Usual.WORD
    if name in _IDS:
        return Usual.ID
    if name in _TEXTS:
        return Usual.TEXT
    for end, form in _ENDS.items():
        if name.endswith(end) and name != end and (end != "_app" or _APP.search(name)):
            return form if is_selected or end in _FORM_ENDS else Usual.TEXT
    return None

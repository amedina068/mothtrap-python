"""Removes secrets before the event leaves the app.

The key rules are the default PII rules of the Mothtrap server
(docs/event-model.md, "PII rules"), so the SDK and the server agree. The
rules are the same as the rules of mothtrap-php:

- The value of a sensitive key becomes [Filtered]. The key stays. The option
  scrub_fields adds words, and scrub_allow gives keys that these rules do not filter.
- A card number that passes the Luhn check becomes [Filtered]. It never starts with 0, 1
  or 20.
- A sensitive query parameter in a URL becomes key=[Filtered].
- In the webhook URL of a Microsoft Teams workflow or of Google Chat, the same rule applies
  when the URL is in JSON text or is percent-encoded.
- Value patterns in free text: an email address, a bearer token, a JSON Web
  Token, a Mothtrap key, a private key, a bcrypt or Argon2 hash, the user info of
  a URL, and key=value, "key": "value" and "password: value" with a sensitive key.
- The API keys of common services that have a fixed prefix. Only this SDK has
  this rule.
- A part of a URL path that looks like a token.
- A percent-encoded text, for example the URL in a parameter, gets the same rules. When it
  has a secret, no part of it goes out.

Each text rule takes a time that grows in proportion to the length of the
text. Python runs a regular expression with the global lock, so a slow rule
stops all the threads and the event loop of the app. A rule with a variable
part before its fixed part ("://" of a URL, "@" of an email address, ".eyJ" of
a JSON Web Token) looks for the fixed part first, and then reads back from it. Such a
rule, written as one regular expression, reads the same run of characters
again from each character.
"""

from __future__ import annotations

import copy
import functools
import json
import re
from collections.abc import Callable, Iterable, Iterator
from typing import Any, NamedTuple
from urllib.parse import unquote_plus

from mothtrap.serializer import CUT_MARGIN, CutText, cut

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
)

# More words of the SDK. A key that contains one of them is sensitive.
SDK_WORDS = (
    "signature",
    "jwt",
    "bearer",
    "sessid",
    "credential",
    "contrase",
    "cvc",
)

# Two words that are a secret together, with "_" between them or not.
_TWO_WORDS = re.compile(
    r"pass(?:code|phrase)|(?<![a-z])pass_(?:code|phrase|word)|access_?(?:code|key)"
    r"|(?:private|encryption|license)_?key|(?:security|verification|recovery|otp)_?code"
    r"|(?<![a-z])cc_?number|card_?number|credit_?card"
)

# Usual words that contain a word of the rules: "author", but not "authorize", "authentic",
# "possession", "assessId", "secretary", and a number of tokens or of session minutes. The
# other parts of the key still obey the rules, for example "author_token".
_NORMAL = (
    r"author(?!i[sz])(?:(?:s|ed|ing|ity|ship)(?![a-z]))?|authentic(?!a)|possession"
    r"|(?:token|session)s?_?(?:count|limit|lifetime|minutes|seconds)(?=\]|\Z)"
)
_SECRETARY = "secretar(?:y|ies|iats?|ias?|ios?)"
_NORMAL_WORDS = re.compile(rf"{_NORMAL}|assess(?=id)|{_SECRETARY}")
# In the split key, a letter next to these words is a part of the same word.
_NORMAL_SPLIT_WORDS = re.compile(rf"{_NORMAL}|(?<![a-z])assess(?=id)|{_SECRETARY}(?![a-z])")
# The letters that follow "author" with nothing between them, as in "authorspin".
_GLUED = re.compile(r"author([a-z]+)")

# Short words. They match only a whole part of the key. The parts are split
# at "_", ".", "[" and "]", with no number at the end. So "otp_code" and "pin2" match,
# and "footprint" does not.
PART_WORDS = frozenset(("sig", "otp", "pin", "sid"))

# "ssn" and "dsn" match at the start of a part. In the middle of a name, a vowel after them
# is the start of a usual word with "n": "className", "goodsNumber".
_SSN_OR_DSN = re.compile(r"(?:\A|[_.\[\]])[sd]sn|[sd]sn(?:url|enc|id|[^aeiou]|\Z)")

# Short words that match only the last part. So "db_pass" matches and "pass_rate"
# does not. "boarding_pass" does not match.
LAST_PART_WORDS = frozenset(("pass", "dbpass"))

# Very common words. They match only the whole key or its last part after
# "." or "[". So "user[code]" matches and "status_code" does not.
KEY_WORDS = frozenset(("code", "key", "clave"))

# The rules above do not read these forms. Next to a usual word, they are a secret in all
# cases: "author" explains only itself.
_PLURALS = frozenset(word + "s" for word in PART_WORDS)
_SHORT_WORDS = (*PART_WORDS, *LAST_PART_WORDS, *KEY_WORDS)

# With one of these words before it, a word of KEY_WORDS is not sensitive, for example
# "country[code]", "sort.key", and "code" inside "errors".
_NORMAL_PARENTS = {
    "code": frozenset(
        (
            "country",
            "countries",
            "currency",
            "currencies",
            "postal",
            "zip",
            "error",
            "errors",
            "status",
            "exception",
        )
    ),
    "key": frozenset(("sort", "cache")),
}

# What the scrubber does with the value of a key. SPARED is a key that has a word of the
# rules, but that is a usual word or a name of scrub_allow. The rules for the values
# apply to it in all cases.
NORMAL, SENSITIVE, SPARED = range(3)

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
# The same in a JSON text, which can have a backslash before each "/".
_ESCAPED_USER_INFO = re.compile(r"(?<=[A-Za-z0-9+.\-])(:\\+/\\+/[^\s/:@\"]*:)[^\s/@]+@")

# The full user info of a URL: https://TOKEN@host, //name:password@host and
# name:password@host:8080. mothtrap-js has the same patterns. In a JSON text, a slash has
# backslashes. The patterns read one word, from the "@" before to the next "@". Each one
# stops at the next slash or at the next "@".
_WORD = re.compile(r"""[^\s"'`<>]+""")
# After "//" with a ":" before it, the full text up to "@" is user info. With no such ":",
# the text must have a password.
_LINK = re.compile(r"(:\\*)?/\\*/([^/?#]+)\Z")
# A ":" that is not before the port of http://host:8080/path@2, and not in "://".
_COLON = r""":(?![0-9]{1,5}\\*[/,;)\]}]|\\*/\\*/)"""
_PASSWORD_WITH_SLASH = re.compile(rf"(:\\*)?(?<!/)/\\*/(?=[^/?#:\[]*{_COLON}.)")
# The rule for email addresses puts this character after its [Filtered], in the place of the
# "@". The rule for the user info then removes it. No text of an app has it.
_WAS_EMAIL = "\U0010fffe"
_AT = re.compile(f"[@{_WAS_EMAIL}]")
# The rest of a password that has an "@".
_USER_INFO_REST = re.compile(
    rf"[^/?#@{_WAS_EMAIL}]*[@{_WAS_EMAIL}]"
    rf"|[^/?#:\[@{_WAS_EMAIL}]*{_COLON}[^@{_WAS_EMAIL}]*[@{_WAS_EMAIL}]"
)
# The name in name:password@host with no "//". A Windows path is not a password.
_USER_NAME = re.compile(r"(?<![\w.%+~\]\-])\[?([\w.%+~\]\-]+):(?=[^\\])")
# These names are usual before an address, for example mailto:ana@example.com and
# 10:30@office. Then only a port after the host shows that the text is a password.
_NO_USER_NAME = re.compile(
    r"(?:[0-9]+|mailto|e?mail|correo|to|from|cc|bcc|npm|sips?|xmpp|acct)\Z", re.IGNORECASE
)
_HOST_AND_PORT = re.compile(r"[\w.\-]+:[0-9]")
# With no "//", the text after the "@" must be a host: db.example.com, an IP address,
# localhost or proxy:8080. The version in workspace:utils@1.0.0 is not a host.
_HOST = re.compile(
    r"""
    (?:[0-9]{1,3}\.){3}[0-9]{1,3}(?![\w\-]|\.[\w\-])
    |\[[0-9a-f.]*:[0-9a-f:.]*\]
    |[0-9a-f:]*::
    |(?!v?[0-9]+(?:\.[0-9]+)+(?:\.[a-z]+)?(?![\w.]))
    (?:(?:localhost|(?:[\w\-]+\.)+(?:[a-z]{2,24}|xn--[\w\-]+))(?![\w\-]|\.[\w\-])
    |(?=[0-9.]*[a-z_\-])[\w.\-]+:[0-9]{1,5}(?!\w))
    """,
    re.IGNORECASE | re.VERBOSE | re.ASCII,
)
# A webhook URL with its secret in the query, from its host to its end: a workflow of Power
# Automate, which Microsoft Teams uses, and Google Chat. The server has the same rule.
_WEBHOOK = re.compile(
    r"""(?:\.logic\.azure\.(?:com|us|cn)"""
    r"""|\.api\.(?:(?:gov|high)\.)?powerplatform\.(?:com|microsoft\.us|partner\.microsoftonline\.cn)"""
    r"""|\.api\.appsplatform\.us"""
    r"""|(?:\b|%(?:25)*2F)chat\.googleapis\.com)\b[^\s"'`<>]*""",
    re.IGNORECASE,
)
# A text that each host needs. A search for it is faster than the pattern.
_WEBHOOK_MARKS = ("chat.googleapis.", ".logic.azure.", "powerplatform.", ".appsplatform.")
# A secret parameter and its value. In JSON text, "&" and "=" can be \u0026 and \u003d. In the
# query of another URL, a character can be %26 or %2526.
_WEBHOOK_SECRET = re.compile(
    r"((?:[?&;]|\\u0026|%(?:25)*(?:26|3F))(?:sig|key|token)(?:=|\\u003d|%(?:25)*3D))"
    r"(?:[A-Z0-9_.~+/=*\-]|\\u003d|\\/|%(?:25)*(?:2B|2D|2E|2F|3D|5F|7E))+",
    re.IGNORECASE,
)

# The digest of an image after the "@": nginx:1.25@sha256:...
_DIGEST = re.compile(r"sha[0-9]+:")

# A part of a percent-encoded text, and the largest number of such texts in one another.
_ENCODED = re.compile(r"""[^\s"'`<>&=;?#/]+""")
_PERCENT = re.compile(r"%([0-9A-Fa-f]{2})")
_PERCENT_LEVELS = 3

_EMAIL_LOCAL = "abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789._%+-"
_EMAIL_DOMAIN = re.compile(r"@[A-Za-z0-9\-]+(?:\.[A-Za-z0-9\-]+)*\.[A-Za-z]{2,}")

# A JSON Web Token: two base64url parts that start with {" and a signature.
_JWT_PART = "abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789_-"
_JWT_START = re.compile(r"\beyJ[A-Za-z0-9_\-]")
_JWT_END = re.compile(r"\.eyJ[A-Za-z0-9_\-]+\.[A-Za-z0-9_\-]*")

# A quoted value with no end quote, up to the end of the text.
_OPEN_VALUE = re.compile(
    r"""(?<![A-Za-z0-9_.\-\[\]])(["']?)([A-Za-z_][A-Za-z0-9_.\-\[\]]*)\1"""
    r"""\s*[=:]\s*("(?:[^"\\]|\\.)*|'(?:[^'\\]|\\.)*)\Z"""
)

# A key with its value: key=value with no space, key = 'value' with a quoted value, and
# "key": value with a quoted key. A backslash before a quote is not a part of the value. It
# is the end of an escaped text.
_NO_QUOTES = r"""(?:[^\s&,;'"()<>{}\[\]\\]|\\+(?![\\"']))+"""
_KEY_VALUE = re.compile(
    r"""(?<![A-Za-z0-9_.\-\[\]])(["']?)([A-Za-z_][A-Za-z0-9_.\-\[\]]*)\1"""
    r"""(?:(\s*[=:]\s*)("(?:[^"\\]|\\.)*"|'(?:[^'\\]|\\.)*')|(=)(""" + _NO_QUOTES + "))"
)
# A key and its separator, also in an escaped text. The value has its own patterns, because
# the value of a usual key can have a secret, for example url="https://host/?token=...".
_KEY = re.compile(
    r"""(?<![A-Za-z0-9_.\-\[\]])((?:(?<!\\)\\+["']|["'])?)"""
    r"""([A-Za-z_][A-Za-z0-9_.\-\[\]]*)\1(\s*[=:]\s*)"""
)
_QUOTED = re.compile(r""""(?:[^"\\]|\\.)*"|'(?:[^'\\]|\\.)*'""")
_NOT_QUOTED = re.compile(_NO_QUOTES)
_ESCAPED_QUOTE = re.compile(r"""\\+["']""")

# "key": "value" of a JSON text that is a string of another JSON text. Each quote has one
# or more backslashes before it.
_ESCAPED_KEY = re.compile(r"""(?<!\\)(\\+)"([A-Za-z_][A-Za-z0-9_.\-\[\]]*)\1"\s*:\s*\1\"""")

# These words end the name in "password: value". A name such as "code" or "session" is
# also a usual word of a sentence before ":".
_STRONG_WORDS = (
    "password",
    "passwd",
    "pwd",
    "passphrase",
    "secret",
    "token",
    "api_key",
    "apikey",
    "access_key",
    "private_key",
    "encryption_key",
    "credential",
    "credentials",
)

_VALUE_QUOTES = ('"', "'", "\\")

# The largest number of JSON texts in one another, and the largest growth of a JSON text.
_JSON_LEVELS = 4
_JSON_GROWTH = 4

# The end of the key can be missing, because the text was cut.
_PRIVATE_KEY = re.compile(
    r"-----BEGIN [A-Z0-9 ]{0,40}PRIVATE KEY(?: BLOCK)?-----"
    r".*?(?:-----END [A-Z0-9 ]{0,40}PRIVATE KEY(?: BLOCK)?-----|\Z)",
    re.DOTALL,
)
# A header in a text. The scheme of "Authorization" is not a secret. A cookie has pairs.
_HEADER = re.compile(
    r"(?<![A-Za-z0-9_.\-\[\]])(?:"
    r"(authorization)(:[ \t]*(?:(?:basic|bearer|token|apikey|negotiate|ntlm)[ \t]+)?)"
    r"([^\s,;\"']+)"
    r"|(x-api-key)(:[ \t]*)([^\s,;\"']+)"
    r"|((?:set-)?cookie)(:[ \t]*)([^\s,;\"']+(?:;[ \t]*[^\s,;\"'=]+=[^\s,;\"']*)*))",
    re.IGNORECASE,
)
# The place of a value in a query, for example ":name1" or "$1".
_PLACEHOLDER = re.compile(r":[A-Za-z_][A-Za-z0-9_]*|\$[0-9]+")

# A key, a string or a number of a JSON text with no spaces.
_JSON_TOKEN = re.compile(r'"(?:[^"\\]|\\.)*":?|-?[0-9][0-9.eE+\-]*')
_BEARER = re.compile(r"\s*bearer\s+\S", re.IGNORECASE)

_CARD = re.compile(r"[0-9](?:[ -]?[0-9]){12,18}")
# No card number starts so. A time in milliseconds starts with 1, and a date with 20.
_NO_CARD = ("0", "1", "20")
_FIRST_NUMBER = re.compile(r"(?:20[0-9]{2}-[0-9]{2}-[0-9]{2}|[0-9]+)[ -]")
_UUID = re.compile(r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$", re.IGNORECASE)
_UUID_IN_TEXT = re.compile(
    r"(?<![0-9a-f])[0-9a-f]{8}-(?:[0-9a-f]{4}-){3}[0-9a-f]{12}(?![0-9a-f])", re.IGNORECASE
)
_TOKEN_PART = re.compile(r"^[A-Za-z0-9_\-]+$")
_SCHEME_HOST = re.compile(r"^[a-z][a-z0-9+.\-]*://[^/]*", re.IGNORECASE)
# The names of a phone number, but not "mobile_app" or "microphone". Its digits can pass the
# check of a card number.
_PHONE = re.compile(
    r"(?:\A|_|tele|cell|home|work|user)"
    r"(?:phone|mobile|whatsapp|tel[e\u00e9]fono|celular|cell|tel|m[o\u00f3]vil)(?:e?s)?"
    r"(?:_?(?:numbers?|no|num|numero|home|work|mobile|cell|fijo|raw|primary|secondary)){0,2}"
    r"_?[0-9]*\Z"
)
# The form of a phone number: 15 digits at most, as in the standard E.164. Most cards have 16.
_PHONE_VALUE = re.compile(r"\s*\+?(?:[\s()./\-]*[0-9]){1,15}[\s()./\-]*")
_KEY_PARTS = re.compile(r"[_.\[\]]+")
_LAST_PARTS = re.compile(r"[.\[\]]+")
# _ACRONYMS and _LAST_WORD look back. Thus they read a long run of letters only one time.
_ACRONYMS = re.compile(r"(?<=[A-Z]{2})s(?![a-z])")
_CAMEL = re.compile(r"(?<=[a-z0-9])(?=[A-Z])|(?<=[A-Z])(?=[A-Z][a-z])")
_LAST_WORD = re.compile(r"(?<![a-z])[a-z]+\Z")


def normalize_key(key: str) -> str:
    return key.lower().replace("-", "_").replace(" ", "_")


def split_key(key: str) -> str:
    """The words of "dbPass" and of "DBPass" are "db_pass". "PINs" is the word "pin"."""
    return normalize_key(_CAMEL.sub("_", _ACRONYMS.sub("", key)))


def squash_key(key: str) -> str:
    """The name with no upper case, no "-" and no "_"."""
    return normalize_key(key).replace("_", "")


def _is_normal_in(parent: str, name: str) -> bool:
    """True for "code" in "paymentError", for example."""
    words = _NORMAL_PARENTS.get(name)
    last = _LAST_WORD.search(split_key(parent)) if words else None
    return words is not None and last is not None and last.group() in words


class Scrubber:
    """Applies the key rules and the text rules of the module docstring."""

    def __init__(self, extra_words: Iterable[str] = (), allow: Iterable[str] = ()) -> None:
        self._extra = tuple(dict.fromkeys(normalize_key(word) for word in extra_words if word))
        self._allowed = frozenset(squash_key(name) for name in allow)
        names = "|".join(
            f"(?<={re.escape(word).replace('_', '[_-]')})"
            for word in (*_STRONG_WORDS, *self._extra)
        )
        self._colon = re.compile(
            r"(?<![A-Za-z0-9_.\-\[\]])([A-Za-z_][A-Za-z0-9_.\-]*)"
            rf"(?:{names})(:[ \t]*)([^\s,;\"'()<>{{}}\[\]]{{6,}})",
            re.IGNORECASE,
        )
        # An app has the same keys in many events.
        self._rule = functools.lru_cache(maxsize=2048)(self._find_rule)
        # The frames of one app have the same source lines in many events.
        self._line = functools.lru_cache(maxsize=4096)(self.scrub_text)
        self._reads_usual_keys = True
        self._reads_user = False

    def for_user(self) -> Scrubber:
        """The same rules for the user that the app gave.

        They find the credentials and keep the personal data: an email address stays, and
        the digits of a phone number are not a card number.
        """
        scrubber = copy.copy(self)
        scrubber._reads_user = True
        return scrubber

    def is_sensitive(self, key: str, parent: str = "") -> bool:
        """True when the value must not go out. ``parent`` is the key of the outer dict."""
        return self.rule(key, parent) == SENSITIVE

    def rule(self, key: str, parent: str = "") -> int:
        # A long name is not a key of the app. The cache must not keep it.
        found = self._rule(key) if len(key) <= 200 else self._find_rule(key)
        if (
            found == SENSITIVE
            and parent
            and key.lower() in _NORMAL_PARENTS
            and _is_normal_in(parent, key.lower())
            and not self._is_extra(key)
        ):
            return SPARED
        return found

    def _is_extra(self, key: str) -> bool:
        forms = (normalize_key(key), split_key(key))
        return any(word in form for word in self._extra for form in forms)

    def _find_rule(self, key: str) -> int:
        if self._is_extra(key):
            return SENSITIVE
        normal, split = normalize_key(key), split_key(key)
        if not _has_sensitive_word(normal, split):
            return NORMAL
        if squash_key(key) in self._allowed:
            return SPARED
        glued = "".join(_GLUED.findall(split))
        if any(word in glued for word in _SHORT_WORDS):
            return SENSITIVE
        # A usual word ends the part before it and starts the part after it.
        normal = _NORMAL_WORDS.sub("_", normal)
        split = _NORMAL_SPLIT_WORDS.sub("_", split)
        return SENSITIVE if _has_sensitive_word(normal, split, spare=True) else SPARED

    def scrub_item(
        self, key: Any, item: Any, parent: str = "", deep: bool = True, level: int = 0
    ) -> Any:
        """The value of a key. ``deep`` applies the text rules to the value of a normal key."""
        rule = self.rule(key, parent) if isinstance(key, str) else NORMAL
        if rule == SENSITIVE:
            return FILTERED
        name = key if isinstance(key, str) else parent
        if rule == SPARED:
            return self._scrub_spared(item, name, level)
        return self.scrub_deep(item, name, level) if deep else self.scrub(item, name)

    def _scrub_spared(self, item: Any, name: str, level: int) -> Any:
        """The value of a key that looks like a secret, but is not one."""
        if isinstance(item, str) and _BEARER.match(item):
            return f"Bearer {FILTERED}"
        if type(item) is int:
            return FILTERED if _luhn(str(item)) else item
        if isinstance(item, list):
            return [self._scrub_spared(value, name, level) for value in item]
        return self.scrub_deep(item, name, level)

    def scrub(self, value: Any, parent: str = "") -> Any:
        """Applies the key rules at all depths, and the card rule to strings."""
        if isinstance(value, str):
            return self.scrub_card_numbers(value)
        if isinstance(value, dict):
            return {
                key: self.scrub_item(key, item, parent, deep=False) for key, item in value.items()
            }
        if isinstance(value, list):
            return [self.scrub(item, parent) for item in value]
        return value

    def scrub_deep(self, value: Any, parent: str = "", level: int = 0) -> Any:
        """Applies the key rules to the keys and the text rules to the strings.

        The JSON text of a dict or a list gets the same rules as the dict or the list.
        ``level`` is the number of JSON texts around the value.
        """
        if isinstance(value, str):
            return self._scrub_string(value, parent, level)
        if isinstance(value, dict):
            return {
                key: self.scrub_item(key, item, parent, level=level) for key, item in value.items()
            }
        if isinstance(value, list):
            return [self.scrub_deep(item, parent, level) for item in value]
        return value

    def scrub_text(self, text: str) -> str:
        """Applies the text rules to free text, for example an exception message."""
        if not text:
            return text
        if type(text) is CutText:
            return self._scrub_cut(text, Scrubber.scrub_text)
        return self._scrub_encoded(text, Scrubber._scrub_plain_text)

    def scrub_name(self, text: str) -> str:
        """The rules for the values, with no rule for card numbers. An id can have its digits."""
        if type(text) is CutText:
            return self._scrub_cut(text, Scrubber.scrub_name)
        return self._scrub_encoded(text, Scrubber._scrub_plain_name)

    def _scrub_plain_text(self, text: str) -> str:
        return _filter_user_info(self.scrub_card_numbers(self._scrub_values(text)))

    def _scrub_plain_name(self, text: str) -> str:
        return _filter_user_info(self._scrub_values(text))

    def _scrub_encoded(
        self, text: str, rule: Callable[[Scrubber, str], str], levels: int = _PERCENT_LEVELS
    ) -> str:
        """Applies a rule to the text, and to each percent-encoded text in it."""
        text = rule(self, text)
        if not levels or "%" not in text:
            return text

        def replace(match: re.Match[str]) -> str:
            part = match.group()
            # An incorrect code must not stop the read of the others.
            read = _PERCENT.sub(lambda code: chr(int(code.group(1), 16)), part)
            if read == part or self._scrub_encoded(read, rule, levels - 1) == read:
                return part
            return FILTERED

        return _ENCODED.sub(replace, text)

    def scrub_line(self, text: str) -> str:
        return self.scrub_text(text) if type(text) is CutText else self._line(text)

    def _scrub_cut(self, text: CutText, rule: Callable[[Scrubber, str], str]) -> str:
        """Applies a rule to the text from before the cut, and then cuts it again."""
        limit = len(text)
        if text.is_full:
            return str(cut(rule(self, text.source), limit))
        # The source also has an end inside a value. The rule for the value of a usual key can
        # filter a quote, so the plain rules find a value with no end before it.
        plain = copy.copy(self)
        plain._reads_usual_keys = False
        out = rule(self, plain._filter_open_value(rule(plain, text.source)))
        # The rule does not know a secret at the end, so the last characters after the last
        # known secret do not go out.
        known = out.rfind(FILTERED) + len(FILTERED) if FILTERED in out else 0
        room = min(limit - 3, max(len(out) - CUT_MARGIN, known))
        return self._filter_open_value(out)[:room] + "..."

    def _filter_open_value(self, text: str) -> str:
        """Filters a secret at the end that is longer than the text."""
        match = _OPEN_VALUE.search(text)
        if match is not None and self.is_sensitive(match.group(2)):
            text = text[: match.start(3)] + FILTERED
        for start, _, is_closed in self._find_secrets(text) if self._reads_usual_keys else ():
            if not is_closed:
                text = text[:start] + FILTERED
                break
        token = _JWT_START.search(text, len(text.rstrip(_JWT_PART + ".")))
        return text if token is None else text[: token.start()] + FILTERED

    def scrub_url(self, url: str) -> str:
        """Scrubs a URL: the user info, the token-like path parts and the query."""
        if type(url) is CutText:
            return self._scrub_cut(url, Scrubber.scrub_url)
        # This rule needs the full URL.
        url = _filter_webhooks(url)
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
        if type(query) is CutText:
            return self._scrub_cut(query, Scrubber.scrub_query_string)
        query = _filter_webhooks(query)
        out = []
        for pair in query.split("&") if query else []:
            name, sep, value = pair.partition("=")
            is_sensitive = self.is_sensitive(unquote_plus(name))
            # A text with no "=" is a name here, and a URL can be before the "=".
            clean = self.scrub_text(name)
            if clean != name:
                name, pair = clean, clean + sep + value
            if is_sensitive:
                out.append(name + "=" + FILTERED)
            elif sep:
                decoded = unquote_plus(value)
                is_secret = self.scrub_text(decoded) != decoded or self._has_escaped_secret(decoded)
                out.append(name + "=" + FILTERED if is_secret else pair)
            else:
                out.append(pair)
        return "&".join(out)

    def _has_escaped_secret(self, text: str) -> bool:
        """True for a sensitive key before a backslash. The place of its value is not certain."""
        return "=\\" in text and any(
            text.startswith("\\", match.end()) and self.is_sensitive(match.group(2))
            for match in _KEY.finditer(text)
        )

    def scrub_path(self, url: str) -> str:
        """A path part that looks like a token becomes [Filtered]."""
        match = _SCHEME_HOST.match(url)
        start = match.end() if match else 0
        parts = [
            FILTERED if _is_token_like(part) else self.scrub_card_numbers(self._scrub_values(part))
            for part in url[start:].split("/")
        ]
        # The user info and a percent-encoded text can have more than one part.
        return self.scrub_text(url[:start] + "/".join(parts))

    def scrub_body(self, body: str, form: bool = False) -> str:
        """Scrubs a request body that is a string."""
        if type(body) is CutText:
            return self._scrub_cut(body, functools.partial(Scrubber.scrub_body, form=form))
        if _is_json_like(body):
            return self._scrub_json(body)[0]
        if form or _is_pairs(body):
            return self.scrub_query_string(body)
        return self.scrub_text(body)

    def _scrub_string(self, text: str, parent: str, level: int = 0) -> str:
        if not _is_json_like(text):
            is_phone = (
                self._reads_user
                and _PHONE_VALUE.fullmatch(text) is not None
                and _PHONE.search(split_key(parent)) is not None
            )
            return self.scrub_name(text) if is_phone else self.scrub_text(text)
        if type(text) is CutText:
            rule = functools.partial(Scrubber._scrub_string, parent=parent, level=level)
            return self._scrub_cut(text, rule)
        out, is_changed = self._scrub_json(text, parent, level)
        return out if is_changed else text

    def _scrub_json(self, text: str, parent: str = "", level: int = 0) -> tuple[str, bool]:
        """The JSON text with the rules, and True when a rule changed it.

        The rules for the values read the keys and the numbers also. They do not read the
        full text at one time, because ``"author":"Ann"`` looks like a key with a secret.

        Each level of JSON in JSON doubles the backslashes of the text in it. A small text
        can hide them as ``\\u005c``, so the levels and the size of the result have a limit.
        """
        if level >= _JSON_LEVELS:
            return FILTERED, True
        repeated = False

        def make(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
            nonlocal repeated
            found = dict(pairs)
            # The dict keeps only the last value of a key. The text has all of them.
            repeated = repeated or len(found) != len(pairs)
            return found

        try:
            decoded = json.loads(text, object_pairs_hook=make)
            before = _to_json(decoded)
            if "PRIVATE KEY" in before:
                # The key can have each of its lines in its own string.
                hidden = _PRIVATE_KEY.sub(FILTERED, before)
                if hidden != before:
                    return self._scrub_json(hidden, parent, level)[0], True
            out = _to_json(self.scrub_deep(decoded, parent, level + 1))
            if len(out) > _JSON_GROWTH * len(text) + 1000:
                return FILTERED, True
            out = _JSON_TOKEN.sub(self._json_token, out)
            return out, repeated or out != before
        except (ValueError, RecursionError):
            # The text is not JSON, or it has too many levels.
            return self.scrub_text(self.filter_json_keys(text)), True

    def _json_token(self, match: re.Match[str]) -> str:
        """Applies the rules for the values to a key and to a number of a JSON text."""
        token = match.group()
        if token.endswith('":'):
            key = json.loads(token[:-1])
            clean = self.scrub_text(key)
            return token if clean == key else _to_json(clean) + ":"
        if token[0] == '"' or self.scrub_card_numbers(token) == token:
            return token
        return _to_json(FILTERED)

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
        if type(text) is CutText:
            return self._scrub_cut(text, Scrubber.scrub_card_numbers)
        if not any(char.isdigit() for char in text):
            return text
        return _filter_cards(text)

    def _scrub_values(self, text: str) -> str:
        text = _filter_webhooks(text)
        if "PRIVATE KEY" in text:
            text = _PRIVATE_KEY.sub(FILTERED, text)
        if any(mark in text for mark in _API_KEY_MARKS):
            text = _API_KEY.sub(FILTERED, text)
        lower = text.lower()
        if not any(mark in text for mark in "@=:$") and not any(
            mark in lower for mark in ("eyj", "rb", "mt", "bearer")
        ):
            return text
        text = _filter_url_passwords(text)
        if ":\\" in text:
            text = _ESCAPED_USER_INFO.sub(r"\1" + FILTERED + "@", text)
        for pattern, replacement in _VALUE_PATTERNS:
            text = pattern.sub(replacement, text)
        text = _filter_web_tokens(text)
        for pattern, replacement in _LATER_PATTERNS:
            text = pattern.sub(replacement, text)
        if '\\"' in text:
            text = self._filter_escaped_values(text)
        text = _KEY_VALUE.sub(self._key_value_replacement, text)
        if ":" in text:
            text = _HEADER.sub(self._header_replacement, text)
            text = self._colon.sub(self._colon_replacement, text)
        # This rule reads the value of a usual key. It can read a text with a missing quote
        # in another way, so it is the last one: it only removes more.
        if not self._reads_user:
            text = _filter_emails(text)
        return self._filter_nested_values(text) if self._reads_usual_keys else text

    def _filter_escaped_values(self, text: str) -> str:
        out: list[str] = []
        done = 0
        searched = 0
        while (match := _ESCAPED_KEY.search(text, searched)) is not None:
            searched = match.end()
            if not self.is_sensitive(match.group(2)):
                continue
            out.append(text[done:searched] + FILTERED)
            quote = match.group(1) + '"'
            end, after = _find_escaped_end(text, searched, len(text), quote)
            # With no end of its own, the value can be all the rest of the text.
            done = searched = end if end < after else len(text)
        return "".join(out) + text[done:] if out else text

    def _colon_replacement(self, match: re.Match[str]) -> str:
        """Filters "password: value" when the value is not a usual word."""
        key, separator, value = match.groups()
        is_mixed = any(map(str.isdigit, value)) and any(map(str.isalpha, value))
        # A parser tells about a short token, for example "Unexpected token: name42".
        is_short = key.lower().endswith("token") and len(value) < 16
        if (
            is_mixed
            and not is_short
            and _PLACEHOLDER.fullmatch(value) is None
            and self.is_sensitive(key)
        ):
            return key + separator + FILTERED
        return match.group(0)

    def _header_replacement(self, match: re.Match[str]) -> str:
        """Filters the value of a header, but not "Authorization: missing"."""
        key, separator, value = (part for part in match.groups() if part is not None)
        full = (separator + value).lstrip(": \t")
        if (
            value != FILTERED
            and (len(full) >= 16 or any(map(str.isdigit, value)))
            and _PLACEHOLDER.fullmatch(value) is None
            and self.is_sensitive(key)
        ):
            return key + separator + FILTERED
        return match.group(0)

    def _key_value_replacement(self, match: re.Match[str]) -> str:
        key_quote, key, separator, quoted, equals, _ = match.groups()
        # "key: value" with no quotes is often prose, for example "code: 'E1'".
        prose = key_quote == "" and separator is not None and separator.strip() == ":"
        if prose or not self.is_sensitive(key):
            return match.group(0)
        if quoted is None:
            return key_quote + key + key_quote + equals + FILTERED
        return key_quote + key + key_quote + separator + quoted[0] + FILTERED + quoted[0]

    def _filter_nested_values(self, text: str) -> str:
        out: list[str] = []
        done = 0
        for start, end, is_closed in self._find_secrets(text):
            if is_closed:
                out.append(text[done:start] + FILTERED)
                done = end
        return "".join(out) + text[done:] if out else text

    def _find_secrets(self, text: str) -> Iterator[tuple[int, int, bool]]:
        """The start and the end of the value of each sensitive key, with no quotes.

        The value of a usual key is a text of its own, for example a URL. The search goes on
        in this value and stops at its end. Then it goes on after the value. Thus an empty
        value in a URL never takes the quote of the URL. Each character is in a small number
        of values, so the time grows with the length of the text.

        The last item is false for a value with an open quote and no end.
        """
        # The end of each value around the search, and the place where the search goes on.
        outer = [_Value(0, len(text), len(text))]
        searched = 0
        while True:
            around = outer[-1]
            match = _KEY.search(text, searched, around.end)
            if match is None:
                if len(outer) == 1:
                    return
                searched = outer.pop().after
                continue
            quote, key, separator = match.groups()
            searched = match.end()
            if separator != "=" and text[searched : searched + 1] not in _VALUE_QUOTES:
                # "key: value" with no quotes has no value here.
                continue
            if around.is_plain:
                value = _Value(searched, around.end if separator == "=" else searched, around.end)
            else:
                value = _find_value(text, searched, around.end, separator == "=")
            prose = quote == "" and separator.strip() == ":"
            if not prose and self.is_sensitive(key):
                if value.start < value.end or value.start > searched or not value.is_closed:
                    yield value.start, value.end, value.is_closed
                    searched = value.after
            elif value.end > searched and value.is_closed and not around.is_plain:
                outer.append(value)
                searched = value.start


class _Value(NamedTuple):
    start: int
    end: int
    # The place after the quote.
    after: int
    # True for a value with no quotes. A value in it has the same end.
    is_plain: bool = False
    is_closed: bool = True


def _find_value(text: str, start: int, limit: int, is_direct: bool) -> _Value:
    """The value that starts here and ends before the limit.

    ``is_direct`` is true for "key=". Only then the value can have no quotes.
    """
    quoted = _QUOTED.match(text, start, limit)
    if quoted is not None:
        return _Value(start + 1, quoted.end() - 1, quoted.end())
    if start < limit and text[start] in "\"'":
        if limit < len(text):
            # The value around it ends first.
            return _Value(start + 1, limit, limit)
        return _Value(start, start, start, is_closed=False)
    escaped = _ESCAPED_QUOTE.match(text, start, limit)
    if escaped is not None:
        return _Value(
            escaped.end(), *_find_escaped_end(text, escaped.end(), limit, escaped.group())
        )
    plain = _NOT_QUOTED.match(text, start, limit) if is_direct else None
    end = start if plain is None else plain.end()
    return _Value(start, end, end, is_plain=True)


def _find_escaped_end(text: str, start: int, limit: int, quote: str) -> tuple[int, int]:
    """The end of a value after an escaped quote, and the place after its quote.

    A quote with more backslashes is in the value. If the value has no end of its own, a
    quote with fewer backslashes ends it, because this quote ends a text around the value.
    """
    end = text.find(quote, start, limit)
    while end != -1 and text[end - 1] == "\\":
        end = text.find(quote, end + len(quote), limit)
    if end != -1:
        return end, end + len(quote)
    end = text.find(quote[-1], start, limit)
    while end != -1 and text.startswith(quote, end + 1 - len(quote)):
        end = text.find(quote[-1], end + 1, limit)
    if end == -1:
        return limit, limit
    while text[end - 1] == "\\":
        end -= 1
    return end, end


def _has_sensitive_word(normal: str, split: str, spare: bool = False) -> bool:
    """The default key rules. With ``spare``, some words are usual after another word."""
    if any(word in normal or word in split for word in (*DEFAULT_WORDS, *SDK_WORDS)):
        return True
    if _TWO_WORDS.search(normal) or _TWO_WORDS.search(split):
        return True
    if _SSN_OR_DSN.search(normal) or _SSN_OR_DSN.search(split):
        return True
    # "sID" is one word in one form and two words in the other. "dbPass" is the opposite.
    return any(_has_short_word(form, spare) for form in {normal, split})


def _has_short_word(key: str, spare: bool) -> bool:
    parts = [part.rstrip("0123456789") for part in _KEY_PARTS.split(key) if part]
    if not parts:
        return False
    if not PART_WORDS.isdisjoint(parts) or (spare and not _PLURALS.isdisjoint(parts)):
        return True
    if parts[-1] in LAST_PART_WORDS and not (spare and parts[-2:] == ["boarding", "pass"]):
        return True
    names = [part for part in _LAST_PARTS.split(key) if part]
    if names[-1] not in KEY_WORDS:
        return False
    return not (spare and len(names) > 1 and _is_normal_in(names[-2], names[-1]))


def _filter_webhooks(text: str) -> str:
    """Filters the secret parameters of a webhook URL."""
    lower = text.lower()
    if not any(mark in lower for mark in _WEBHOOK_MARKS):
        return text
    return _WEBHOOK.sub(
        lambda url: _WEBHOOK_SECRET.sub(r"\1" + FILTERED, url.group()),
        text,
    )


def _filter_user_info(text: str) -> str:
    """Replaces the full user info of each URL. It is the last rule: it only removes more."""
    if _AT.search(text) is None:
        return text
    return _WORD.sub(_filter_word, text).replace(_WAS_EMAIL, "")


def _filter_word(match: re.Match[str]) -> str:
    word = match.group()
    out: list[str] = []
    done = 0
    mark = ""
    # The index after the last "@" of a password that has an "@".
    end = 0
    while (at := _AT.search(word, done)) is not None:
        was_email = mark == _WAS_EMAIL
        before = word[done : at.start()]
        mark = at.group()
        done = at.end()
        if end < done:
            end = done
            while (rest := _USER_INFO_REST.match(word, end)) is not None:
                end = rest.end()
        # The rule for email addresses removed the host.
        is_host = word[end - 1] == _WAS_EMAIL or bool(_HOST.match(word[end : end + 300]))
        if was_email and before.startswith(":") and "/" not in before:
            size = len(before) if is_host else 0  # user@example.com:password@host.com
        elif _DIGEST.match(word, done):
            size = 0
        else:
            size = _user_info_size(before, word[end : end + 300], is_host)
        # "contact:ana@example.com" is "contact:[Filtered]" at this time.
        if size and not (mark == _WAS_EMAIL and before.endswith(":" + FILTERED)):
            before = before[: len(before) - size] + FILTERED
            done = end
            mark = word[end - 1]
        out.append(before + mark)
    return "".join(out) + word[done:]


def _user_info_size(before: str, after: str, is_host: bool) -> int:
    """The length of the user info before an "@", or 0. ``after`` starts with the host."""
    link = _LINK.search(before)
    if link is not None and link.group(1):
        return len(link.group(2))
    password = _PASSWORD_WITH_SLASH.search(before)
    # The "@" of an XPath: //ns:item[@id=1] and //ns:item/@id.
    if (
        not is_host
        and before.endswith(("[", "(", "/"))
        and not (password is not None and password.group(1))
    ):
        return 0
    if link is not None and ":" in link.group(2):
        return len(link.group(2))
    if password is not None:
        return len(before) - password.end()
    if not is_host:
        return 0
    start = max(before.rfind(mark) for mark in "/?#") + 1
    has_port = _HOST_AND_PORT.match(after) is not None
    for name in _USER_NAME.finditer(before, start):
        if has_port or not (_NO_USER_NAME.match(name.group(1)) or before[-1] in ",;([{"):
            return len(before) - name.start()
    return 0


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
        out.append(text[done:start] + FILTERED + _WAS_EMAIL)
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


def _filter_cards(text: str) -> str:
    out: list[str] = []
    done = 0
    searched = 0
    while (match := _CARD.search(text, searched)) is not None:
        found = match.group()
        searched = match.end()
        if found.startswith(_NO_CARD):
            # A number or a date can be before a card number: "0 4111 1111 1111 1111".
            first = _FIRST_NUMBER.match(found)
            searched = searched if first is None else match.start() + first.end()
        elif _luhn("".join(char for char in found if char.isdigit())) and not (
            "-" in found and _is_in_uuid(match)
        ):
            out.append(text[done : match.start()] + FILTERED)
            done = searched
    return "".join(out) + text[done:] if out else text


def _is_in_uuid(match: re.Match[str]) -> bool:
    """True for a part of a UUID. About 1 of 500 task ids has the digits of a card number."""
    around = match.string[max(0, match.start() - 36) : match.end() + 36]
    return any(match.group(0) in found for found in _UUID_IN_TEXT.findall(around))


def _luhn(digits: str) -> bool:
    if not 13 <= len(digits) <= 19 or digits.startswith(_NO_CARD):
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


def _to_json(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"))


def _is_json_like(text: str) -> bool:
    return text.lstrip()[:1] in ("{", "[")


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

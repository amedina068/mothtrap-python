"""The rules of the app for one place of an event.

A place is the data that the app writes, or the input of a request.
"""

from __future__ import annotations

import copy
import re
from collections.abc import Callable, Iterable, Mapping
from typing import Any
from urllib.parse import unquote_plus

from mothtrap import _logger
from mothtrap._scrub import facts, fields, jsontext, keys, route
from mothtrap._scrub.cards import filter_all_cards, filter_cards
from mothtrap._scrub.cuts import scrub_cut
from mothtrap._scrub.secret import NO, NOT_OBJECT, RANDOM, UNCLEAR, YES, Secret
from mothtrap._scrub.source import FILTERED, Budget
from mothtrap._scrub.text import filter_emails, filter_private_keys, filter_text, host_length
from mothtrap._scrub.webhooks import filter_webhooks
from mothtrap._scrub.words import has_sensitive_word
from mothtrap.serializer import TRUNCATED, CutText

# No known form of a secret is shorter.
_SHORTEST_SECRET = 8
# How many times a text can be percent-encoded.
_ENCODED_LEVELS = 3
_ENCODED = re.compile(r"""[^\s"'`<>&=;?#/]+""")
_PERCENT = re.compile(r"%([0-9A-Fa-f]{2})")

# The parameters that come with the "code" of an OAuth request.
_OAUTH_NAMES = ("grant_type", "redirect_uri", "code_verifier")
# The headers that hold a login or a cookie.
_SECRET_HEADERS = frozenset(("authorization", "proxy-authorization", "cookie", "set-cookie"))
# The headers that hold a URL.
_URL_HEADERS = frozenset(("referer", "origin"))
_MAX_CACHED_KEYS = 1000
# The cache does not keep a longer key.
_MAX_CACHED_LENGTH = 100
# The value of a usual key, such as "author" or "token_count", can still show that it is a secret.
_MIN_CARD = 10**12
_BEARER = re.compile(r"\s*bearer\s+\S", re.IGNORECASE | re.ASCII).match
_ESCAPED_VALUE = re.compile(r"([A-Za-z0-9_.\-\[\]]{1,64})=\\")
# A field of JSON text and an element of XML that the rules filtered.
_CLEAN_PAIR = re.compile(r"""(["'])[^"'\\]*\1\s*:\s*["']?\[Filtered\]["']?""").sub
_CLEAN_TAG = re.compile(r"<[\w:.\-]+(?:\s[^<>]*)?>\[Filtered\]</[\w:.\-]+\s*>").sub
_ATTRIBUTES = re.compile(r"<[\w:.\-]+\s[^<>]*").findall
_HAS_SCHEME = re.compile(r"[A-Za-z][A-Za-z0-9+.\-]*://", re.ASCII).match
_IS_URL = re.compile(r"\s*[A-Za-z][A-Za-z0-9+.\-]*://\S+\s*\Z", re.ASCII).match
_SPACE = re.compile(r"\s").search
_PAIR = re.compile(r"[^=\s]+=", re.ASCII).match


class Rules:
    def __init__(self, words: Iterable[str] = (), allowed: Iterable[str] = ()) -> None:
        # The words of the app, in the form of keys.normal().
        self._words = tuple(dict.fromkeys(keys.normal(word) for word in words if word))
        # The names of scrub_allow, in the form of keys.exact().
        self._allowed = frozenset(keys.exact(name) for name in allowed)
        # The rule for each key. All the copies of an object have the same cache.
        self._cache: dict[tuple[bool, bool, bool, str, str], Secret] = {}
        # The value is in an answer or in an error, for example in "response". There, "code" is
        # the cause.
        self._in_answer = False
        # The value is in an object such as "session", at each depth.
        self._in_session = False
        # The value is in the data of the user. The app gives it on purpose.
        self.of_user = False
        # The value is a parameter, a header or a part of a body.
        self.is_input = False
        # The value is a header or a field of a body. There, an email address stays.
        self.keeps_emails = False
        # The text is a line of the source code of the app.
        self.is_source = False
        # The work that is left for the event. None: no limit.
        self.budget: Budget | None = None

    def of_input(self) -> Rules:
        """The same rules for the input of a request."""
        rules = copy.copy(self)
        rules.is_input = True
        return rules

    def _with_emails(self) -> Rules:
        """The same rules for the headers and for the fields of a body."""
        rules = copy.copy(self)
        rules.keeps_emails = True
        return rules

    def for_user(self) -> Rules:
        """The same rules for the user: a phone number with "+" is not a card number."""
        rules = copy.copy(self)
        rules.of_user = True
        return rules

    def for_source(self) -> Rules:
        """The rules for a line of source code.

        There, the value of a key is most times code. Only a text is a secret.
        """
        rules = copy.copy(self)
        rules.is_source = True
        # In a query in a source line, "code" is a code of one use.
        rules.is_input = True
        return rules

    def with_budget(self, budget: Budget) -> Rules:
        """The same rules with a limit for their work."""
        rules = copy.copy(self)
        rules.budget = budget
        return rules

    def under(self, name: str) -> Rules:
        """The rules for the value of the object with this name."""
        answers = keys.answers(name)
        in_answer = self._in_answer if answers is None else answers
        in_session = self._in_session or keys.holder(name) is not None
        if in_answer == self._in_answer and in_session == self._in_session:
            return self
        rules = copy.copy(self)
        rules._in_answer = in_answer
        rules._in_session = in_session
        return rules

    def rule(self, key: str, parent: str) -> Secret:
        """The rule for a key. ``parent`` is the key of the object that has this key.

        A word of the app wins over the allow list, and the allow list wins over the default
        rules.
        """
        if len(key) + len(parent) > _MAX_CACHED_LENGTH:
            return self._find_rule(key, parent)
        name = (self.is_input, self._in_session, self._in_answer, parent, key)
        found = self._cache.get(name)
        if found is None:
            found = self._find_rule(key, parent)
            if len(self._cache) >= _MAX_CACHED_KEYS:
                self._cache.clear()
            self._cache[name] = found
        return found

    def _find_rule(self, key: str, parent: str) -> Secret:
        if self.has_app_word(key):
            return YES
        if self._in_session and keys.is_session_secret(key):
            found = YES
        else:
            found = keys.rule(key, parent, self.is_input)
            if found is NO and self._in_session and not keys.is_id(key):
                found = RANDOM
        if (
            found is NO
            or (found is UNCLEAR and self._in_answer and keys.is_code(key))
            or keys.exact(key) in self._allowed
        ):
            return NO
        return found

    def text_rule(self, key: str) -> Secret:
        """The rule for a key in a text.

        The rules do not look at the fields of an object that is not JSON.
        """
        found = self.rule(key, "")
        return YES if found is NOT_OBJECT else found

    def is_secret_pair(self, key: str, value: str) -> bool:
        found = self.rule(key, "")
        if found is RANDOM:
            return facts.is_random_field(key, value)
        return facts.of(key).is_secret_text(value) if found is UNCLEAR else found is not NO

    def has_app_word(self, key: str) -> bool:
        """True when the key has a word of the app. Such a key has no value that stays."""
        return keys.has_word(key, self._words)

    def is_strong(self, key: str) -> bool:
        """True when the key ends with a word such as "password", or with a word of the app."""
        return keys.is_strong(key, self._words)

    def has_strong(self, key: str) -> bool:
        """True when the key is sensitive and contains a word such as "password"."""
        return keys.has_strong(key, self._words) and self.text_rule(key) in (YES, UNCLEAR)

    def deep(self, value: Any, parent: str = "") -> Any:
        """Applies the key rules to the keys and the text rules to the texts, at all depths.

        ``parent`` is the key that has the value. A list gives its own key to its items.
        """
        if isinstance(value, str):
            return self.text(value, parent)
        if isinstance(value, list):
            return [
                TRUNCATED
                if item and isinstance(item, (list, dict)) and self._is_over(0)
                else self.deep(item, parent)
                for item in value
            ]
        return self._fields(value, parent) if isinstance(value, dict) else value

    def _fields(self, values: dict[Any, Any], parent: str) -> dict[Any, Any]:
        """The fields of an object. After the limit, it is still an object with its keys."""
        read = self.reader(values, parent)
        return {key: read(key, value) for key, value in values.items()}

    def reader(self, values: Mapping[Any, Any], parent: str = "") -> Callable[[Any, Any], Any]:
        """The rules for each key of an object and its value."""
        is_oauth = not self.is_input and any(name in values for name in _OAUTH_NAMES)
        has_state = jsontext.STATE in values

        def read(key: Any, value: Any) -> Any:
            if _is_unknown(key):
                return value if _is_plain(value) else FILTERED
            name = full_name(key)
            rules = self.of_input() if is_oauth and keys.is_code(name) else self
            return rules.entry(name, value, parent, has_state)

        return read

    def entry(self, key: str, value: Any, parent: str = "", has_state: bool = False) -> Any:
        """The value of a key after the rules.

        ``has_state`` tells that the object also has the key STATE.
        """
        # The rule for the key of a number is fast, so a number does not need the limit.
        if self._is_over(len(key)) and not isinstance(value, (int, float)):
            return value if _is_plain(value) else TRUNCATED
        if self._hides(key, value, parent, has_state):
            return value if _is_plain(value) and not self.has_app_word(key) else FILTERED
        if not isinstance(value, dict) and _has_clear_secret(value) and keys.is_hinted(key):
            value = _filter_clear_secrets(value)
        if not isinstance(value, (str, list, dict)):
            return value
        # A list gives its own key to its items. A long name goes to no item.
        if keys.is_index(key):
            name = parent
        else:
            name = key if len(key) <= keys.MAX_PARENT else ""
        if isinstance(value, str) and "{" not in value:
            return self.text(value, name)
        return self.under(name).deep(value, name)

    def _hides(self, key: str, value: Any, parent: str = "", has_state: bool = False) -> bool:
        """True when the key tells that the full value is a secret."""
        found = self.rule(key, parent)
        if found is UNCLEAR:
            return facts.of(key, parent, has_state).holds_secret(value)
        if found is RANDOM:
            return facts.is_random_field(key, value)
        return found is not NO and (found is not NOT_OBJECT or not isinstance(value, dict))

    def context(self, key: Any, value: Any) -> Any:
        """The fields of a context after the rules. A context is always an object."""
        name = full_name(key)
        if not isinstance(value, dict):
            return self.entry(name, value)
        self._is_over(len(name))
        if not _is_unknown(key) and not self._hides(name, value):
            return self.under(name).deep(value, name)
        is_kept = self.has_app_word(name)
        return {
            key: item if _is_plain(item) and not is_kept else FILTERED
            for key, item in value.items()
        }

    def text(self, text: str, parent: str = "") -> str:
        """Applies the text rules to one text."""
        if not text:
            return text
        if type(text) is CutText:
            return scrub_cut(text, lambda source: self.text(source, parent))
        return self._read(text, lambda: self._text(text, parent))

    def _is_over(self, size: int) -> bool:
        """Takes the characters of a key. True when the limit of the event is over."""
        if self.budget is None:
            return False
        self.budget.take(size)
        return self.budget.is_over()

    def _read(self, text: str, rules: Callable[[], str]) -> str:
        """Applies rules to a text in the limit of the event."""
        return rules() if self.budget is None or not text else self.budget.read(text, rules)

    def _text(self, text: str, parent: str) -> str:
        rules = self
        if (
            not self.is_input
            and parent
            and "=" in text
            and keys.is_request(parent)
            and _is_pairs(text)
            and (keys.is_input_name(parent) or self._has_secret_code(text, parent))
        ):
            rules = self.of_input()
        # A cut puts "..." after the end of JSON text.
        size = len(text) - (3 if text[0] == '"' and text.endswith("...") else 0)
        try:
            clean = filter_text(text[:size], parent, rules) + text[size:]
            return _encoded(clean, lambda part: filter_text(part, "", rules))
        except _logger.time_limits:
            raise
        except Exception:
            # The event must go out, and a text that no rule read must not.
            return FILTERED

    def user_id(self, text: str) -> str:
        """Applies the text rules to an id. Many ids have 13 to 19 digits, as a card has."""
        if type(text) is CutText:
            return scrub_cut(text, self.user_id)

        def rules(part: str) -> str:
            return filter_text(part, "", self, True)

        return self._read(text, lambda: _encoded(rules(text), rules))

    def _has_secret_code(self, text: str, parent: str) -> bool:
        """True when a "code" in the pairs of a query is a code of one use."""
        if self._in_answer:
            return False
        pairs = (pair.partition("=") for pair in text.split("&"))
        return any(
            keys.is_code(key) and facts.of(key, parent).is_secret_text(value)
            for key, _, value in pairs
        )

    def headers(self, headers: Mapping[Any, Any]) -> dict[Any, Any]:
        """Applies the rules to the headers of a request."""
        out: dict[Any, Any] = {}
        others = self._with_emails()
        for name, value in headers.items():
            full = full_name(name)
            lower = full.lower()
            if lower in _SECRET_HEADERS or _is_unknown(name):
                out[name] = value if value == "" else FILTERED
                continue
            out[name] = (self if lower in _URL_HEADERS else others).entry(full, value)
            if lower in _URL_HEADERS and isinstance(value, str) and out[name] != FILTERED:
                out[name] = self._text_and(self.url, value, full)
        return out

    def crumb(self, data: Any) -> Any:
        """Applies the rules to the data of a breadcrumb.

        It can have the URL and the query of a request.
        """
        clean = self.deep(data)
        if not isinstance(data, dict):
            return clean
        rules = self.of_input()
        for name, read in (("url", rules.url), ("http.query", rules._marked_query)):
            if isinstance(data.get(name), str) and clean[name] != FILTERED:
                clean[name] = self._text_and(read, data[name], name)
        return clean

    def _text_and(self, read: Callable[[str], str], text: str, name: str) -> str:
        """Applies the text rules and then the rules for a URL or a query.

        A rule for a text can filter one part of a parameter, and then the parameter has no
        full secret. So a URL gets its own rules also before the text rules.
        """
        if type(text) is CutText:
            return scrub_cut(text, lambda source: self._text_and(read, source, name))
        return read(self.text(self.url(text) if _HAS_SCHEME(text) else text, name))

    def _marked_query(self, query: str) -> str:
        """Scrubs a query that can start with "?"."""
        return "?" + self.query(query[1:]) if query.startswith("?") else self.query(query)

    def body(self, body: str, is_form: bool) -> str:
        """Scrubs a body that is a text.

        JSON text gets the key rules on its keys, also when it is cut. A form body and k=v pairs
        get the rules of query(), and a body that is one URL gets the rules of url().
        """
        if type(body) is not CutText:
            return self._read(body, lambda: self._body(body, is_form))
        clean = scrub_cut(body, lambda source: self.body(source, is_form))
        if clean == TRUNCATED or is_form or _is_form(body.source) or _IS_URL(body.source):
            return clean
        is_secret = clean.startswith(FILTERED + "...") or has_sensitive_word(body.rest)
        return FILTERED if is_secret else clean

    def _body(self, body: str, is_form: bool) -> str:
        start = body.lstrip(" \t\n\v\f\r")
        if start.startswith(("{", "[")) and not start.startswith(FILTERED):
            is_valid, value = jsontext.decode(body)
            if not is_valid:
                clean = self.text(jsontext.filter_keys(body, "", True, 0, self))
                return FILTERED if has_sensitive_word(_CLEAN_PAIR("", clean)) else clean
            text = jsontext.encode(self._keys_and_numbers(self.deep(value), ""))
            # The body can have each line of a private key in its own string.
            return filter_private_keys(text) if "PRIVATE KEY" in text else text
        if _IS_URL(body):
            # The password can have "?" or "#", and only the rules for a text know its end.
            return self.url(self.text(body))
        clean = self.query(body) if is_form or _is_pairs(body) else self.text(body)
        if is_form or _is_form(body):
            return clean
        # In XML, the rules read the text of an element, but not its attributes.
        rest = body
        if start.startswith("<"):
            rest = _CLEAN_TAG("", clean) + " ".join(_ATTRIBUTES(body))
        return FILTERED if has_sensitive_word(rest) else clean

    def fields_of_body(self, value: Any) -> Any:
        """Applies the rules to a query or a body that the framework read.

        A client can send JSON text or a token with the content type of a form. The framework
        then reads it as a key.
        """
        rules = self._with_emails()
        return rules._keys_and_numbers(rules.deep(value), "")

    def _keys_and_numbers(self, value: Any, parent: str) -> Any:
        """Applies the text rules to each key of a body and the card rule to each number.

        So a token as a key does not stay.
        """
        if isinstance(value, (int, float)) and not isinstance(value, bool):
            number = jsontext.encode(value)
            is_clean = filter_all_cards(number) == number
            return value if is_clean else FILTERED
        if isinstance(value, list):
            return [self._keys_and_numbers(item, parent) for item in value]
        if not isinstance(value, dict):
            return value
        names = {key: self.text(key) for key in value}
        # Two keys can get the same name. No value goes away.
        used = {key for key, name in names.items() if name == key}
        counts: dict[str, int] = {}
        out: dict[str, Any] = {}
        for key, item in value.items():
            name = unique = names[key]
            while name != key and unique in used:
                counts[name] = counts.get(name, 1) + 1
                unique = f"{name} {counts[name]}"
            used.add(unique)
            out[unique] = self._keys_and_numbers(item, key)
        return out

    def url(self, url: str, transaction: str = "") -> str:
        """Scrubs a URL: its login, the parts of its path, its query and its fragment.

        ``transaction`` can be the template of the route.
        """
        if type(url) is CutText:
            return scrub_cut(url, lambda source: self.url(source, transaction))
        return self._read(url, lambda: self._url(url, transaction))

    def _url(self, url: str, transaction: str) -> str:
        # This rule needs the full URL.
        url = filter_webhooks(url)
        query = url.find("?")
        url = self._long_password(url, len(url) if query < 0 else query + 1)
        url, mark, fragment = url.partition("#")
        return self._path_and_query(url, transaction) + mark + self._fragment(fragment)

    def _path_and_query(self, url: str, transaction: str) -> str:
        path, mark, query = url.partition("?")
        return self.path(path, transaction) + mark + self.query(query)

    def _fragment(self, fragment: str) -> str:
        """Scrubs a fragment.

        It can have a route of the page (#/reset?token=x) or parameters (#access_token=x).
        """
        if "?" in fragment or fragment.startswith(("/", "!")):
            return self._path_and_query(fragment, "")
        return self.query(fragment) if "=" in fragment else self.text(fragment)

    def path(self, url: str, transaction: str = "") -> str:
        """Scrubs a URL with no query.

        A part of the path becomes [Filtered] when the route gives it a secret name, or when it
        is like a token.
        """
        if type(url) is CutText:
            return scrub_cut(url, lambda source: self.path(source, transaction))
        return self._read(url, lambda: self._path(url, transaction))

    def _path(self, url: str, transaction: str) -> str:
        host = host_length(url)
        kinds = route.parts(transaction, url[host:], self) if transaction else {}
        if route.Part.SECRET in kinds.values():
            path = [
                FILTERED
                if kinds.get(index) is route.Part.SECRET and not fields.is_plain_text(part)
                else part
                for index, part in enumerate(url[host:].split("/"))
            ]
            url = url[:host] + "/".join(path)
        # The rules for a text read the full URL, for example its login.
        url = self.text(url)
        host = host_length(url)
        path = [
            FILTERED
            if facts.is_token_like(part) and kinds.get(index) is not route.Part.USUAL
            else self.text(part)
            for index, part in enumerate(url[host:].split("/"))
        ]
        rest = "/".join(path)
        if "%2F" in rest or "%2f" in rest or "%3A" in rest or "%3a" in rest:
            # A URL with a login can be in more than one part.
            decoded = unquote_plus(rest)
            if self.text(decoded) != decoded:
                return url[:host] + "/" + FILTERED
        return url[:host] + rest

    def query(self, query: str) -> str:
        """Applies the key rules to the names and the text rules to the values of k=v pairs."""
        if type(query) is CutText:
            return scrub_cut(query, self.query)
        return self._read(query, lambda: self._query(query))

    def _query(self, query: str) -> str:
        # These rules need the full text, because "&amp;" also divides the parameters, and a
        # private key has "=" at its end.
        query = self._long_password(filter_webhooks(query), 0)
        if "PRIVATE KEY" in query:
            query = filter_private_keys(query)
        return "&".join(self._pair(pair) for pair in query.split("&"))

    def query_fields(self, value: Any) -> Any:
        """Applies the rules to a query that the framework read.

        A value with a secret goes away completely.
        """
        return _whole(value, self._keys_and_numbers(self.deep(value), ""))

    def _pair(self, pair: str) -> str:
        key, sign, value = pair.partition("=")
        if not sign:
            # A query with no "=" is a text.
            return self.text(pair)
        name = unquote_plus(key)
        if len(name) >= _SHORTEST_SECRET and self.text(name) != name:
            # The key can be a token, or a URL with a login.
            clean = self.text(key)
            key = clean if clean != key else FILTERED
        is_kept = fields.is_plain_text(value) and not self.has_app_word(name)
        if not is_kept and self.is_secret_pair(name, value):
            return f"{key}={FILTERED}"
        clean = self.text(value)
        is_secret = (
            filter_emails(value) != value
            or self._has_escaped_secret(value)
            or self._is_encoded_secret(clean)
        )
        return f"{key}={FILTERED if is_secret else clean}"

    def _has_escaped_secret(self, value: str) -> bool:
        """True for a secret name before "=" and a backslash. The end of its value is not clear."""
        if "\\" not in value and "%5" not in value:
            return False
        names = _ESCAPED_VALUE.finditer(unquote_plus(value))
        return any(self.is_secret_pair(match[1], "\\") for match in names)

    def _is_encoded_secret(self, value: str) -> bool:
        """True when an encoded value has a secret, for example "Bearer%20abc.def-123456"."""
        if "%" not in value and "+" not in value:
            return False
        decoded = unquote_plus(value)
        return decoded != value and self.text(decoded) != decoded

    def _long_password(self, text: str, start: int) -> str:
        """Filters a password that has "&" or "#" and then an "@": password=a&b#c@db.test.

        The pairs start at the index. The password goes to the end of the part with the last
        "@".
        """
        last = text.rfind("@")
        if last < 0:
            return text
        for pair in text[start:].split("&"):
            end = start + len(pair)
            name, _, value = pair.partition("=")
            if (
                not fields.is_plain_text(value)
                and keys.is_password(name)
                and self.is_secret_pair(unquote_plus(name), value)
            ):
                at = end - len(value)
                if last < at or (last <= end and "#" not in value):
                    break
                stops = [found for mark in "&#" if (found := text.find(mark, last)) >= 0]
                return text[:at] + FILTERED + text[min(stops, default=len(text)) :]
            start = end + 1
        return text


def full_name(key: Any) -> str:
    """The name of a key from before its cut. Its end can tell that the value is a secret."""
    return key.source if type(key) is CutText else str(key)


def _is_unknown(key: Any) -> bool:
    """True when the SDK does not have the end of a very long key. Its value is a secret."""
    return type(key) is CutText and not key.is_full


def _is_clear_secret(value: Any) -> bool:
    if type(value) is int:
        return value >= _MIN_CARD and filter_cards(str(value)) != str(value)
    return isinstance(value, str) and _BEARER(value) is not None


def _has_clear_secret(value: Any) -> bool:
    """True for a card number that is a number, and for a text that starts with "Bearer"."""
    if isinstance(value, list):
        return any(_is_clear_secret(item) for item in value)
    return _is_clear_secret(value)


def _filter_clear_secrets(value: Any) -> Any:
    if isinstance(value, list):
        return [_filter_clear_secrets(item) for item in value]
    if not _is_clear_secret(value):
        return value
    return FILTERED if type(value) is int else f"Bearer {FILTERED}"


def _is_plain(value: Any) -> bool:
    """True for a value that is never a secret: None, True, False and an empty value."""
    if isinstance(value, str):
        return fields.is_plain_text(value)
    return value is None or isinstance(value, bool) or value in ([], {})


def _is_pairs(text: str) -> bool:
    """True for k=v pairs joined by "&": each key is not empty and has no white space."""
    return all(_PAIR(pair) for pair in text.split("&"))


def _is_form(text: str) -> bool:
    """True for pairs in the form of a form: no white space is in the text."""
    return _SPACE(text.strip()) is None and _is_pairs(text)


def _whole(value: Any, clean: Any) -> Any:
    """The clean value, with [Filtered] in place of each text that changed."""
    if isinstance(value, dict) and isinstance(clean, dict) and len(value) == len(clean):
        items = zip(value.values(), clean.items(), strict=True)
        return {key: _whole(item, new) for item, (key, new) in items}
    if isinstance(value, list) and isinstance(clean, list):
        return [_whole(item, new) for item, new in zip(value, clean, strict=True)]
    return clean if clean in (value, TRUNCATED) else FILTERED


def _encoded(text: str, rule: Callable[[str], str], levels: int = _ENCODED_LEVELS) -> str:
    """Filters each percent-encoded part of a text that has a secret after the decoding.

    The place of the secret in the part is not certain, so the full part becomes [Filtered].
    """
    if not levels or "%" not in text:
        return text

    def replace(match: re.Match[str]) -> str:
        part = match.group()
        if "%" not in part:
            return part
        # An incorrect code must not stop the read of the others.
        read = _PERCENT.sub(lambda code: chr(int(code.group(1), 16)), part)
        if read == part or _encoded(rule(read), rule, levels - 1) == read:
            return part
        return FILTERED

    return _ENCODED.sub(replace, text)

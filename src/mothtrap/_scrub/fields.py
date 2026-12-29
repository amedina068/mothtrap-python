"""The rules for a key with a value in a text.

They read "password": "x", password=x, password: x, <password>x</password> and --password x.
The key rules decide which value becomes [Filtered].

The scan looks for the sign between a key and its value, and then reads the key before the sign
and the value after it. A key ends at the sign before it, and the scan goes on after a value
that it filters. So each rule reads a character a fixed number of times. Source stops a hostile
text that finds an exception.
"""

from __future__ import annotations

import re
from typing import TYPE_CHECKING, Any, NamedTuple

from mothtrap._scrub import facts, jsontext, keys, logins
from mothtrap._scrub.secret import COMMON, NO, NOT_OBJECT, RANDOM, UNCLEAR, YES, Secret
from mothtrap._scrub.source import (
    ALNUM,
    BLANKS,
    DIGITS,
    FILTERED,
    LOWER,
    SLASHES,
    SPACE,
    SPACES,
    TABS,
    Chars,
    Edits,
    Source,
    is_alnum,
    is_digits,
)

if TYPE_CHECKING:
    from mothtrap._scrub.rules import Rules

# The maximum length of a key in quotes and of a value in parentheses.
_MAX_SHORT = 256
_MAX_HOST = 253

_QUOTES = "\"'`"
_ONE_QUOTE = {quote: Chars(quote) for quote in _QUOTES}
_ALL_QUOTES = Chars(_QUOTES)
_SIGNS = Chars(":=")
_COLONS = Chars(":")
_EQUALS = Chars("=")
_LESS = Chars("<")
_TAG_MARKS = Chars("<>")
_CLOSE = Chars(")")
_PARENTHESES = Chars("()")
_LINES = Chars("\r\n")
_SIGN_OR_LINE = Chars("=\r\n")
_KEY_STOPS = Chars(_QUOTES + "\\\r\n")
_BLOCK_STOPS = Chars("{}[]\\" + _QUOTES)
_RUN_STOPS = Chars("<@" + _QUOTES + SPACE)
_VALUE_STOPS = Chars("&,;<>" + _QUOTES + SPACE)
_JSON_VALUE_STOPS = Chars(SPACE + _QUOTES + ",}]\\")
_PERCENT_CODE = re.compile("%[0-9A-Fa-f]{2}").fullmatch
_LIST_END = Chars("]\r\n")
_HEADER_STOPS = Chars(SPACE + _QUOTES + ",;")
_OBJECT_NAME = Chars(ALNUM + "_$-")
_HOST_CHARS = Chars(LOWER + DIGITS + ".-")
# The characters of a key with no quotes.
_NAME = Chars(ALNUM + "_.-$%~[]", high=True)
_NAME_OR_COLON = Chars(ALNUM + "_.-$%~[]:", high=True)
# A value can go on after a mark when one of these characters comes next.
_MORE = Chars(ALNUM + "!$#@%^*_+-/~", high=True)
# The characters that can end a value with no quotes.
_BARE_STOPS = Chars("<>&,;()[]{}\"'`\\" + SPACE)
# The end of a text in quotes, with the backslashes before it.
_QUOTE_STOPS = {quote: Chars("\\" + quote) for quote in _QUOTES}

_AFTER_PLAIN = frozenset(",;)]}&<>")
_AFTER_SPACE = frozenset("\"'`\\+.|")
_AFTER_EMPTY = frozenset(SPACE + ",;:.&()[]{}<>/?|+\"'`")
_OPENS = frozenset(SPACE + "=:({[,")
_OPENS_TEXT = frozenset(SPACE + "=:({[,<>")
_CLOSES = frozenset(SPACE + ",;)]}")
_HOST_ENDS = frozenset(SPACE + _QUOTES + ":/?#&,;)]}>\\")
_SOURCE_STOPS = frozenset("$%{<")

_NO_CASE = re.IGNORECASE | re.ASCII
# The rules of a form and the casts of a model, for example 'password' => 'required|min:8'. The
# source lines of a frame have them.
_FIELD_RULE = (
    "(?:required|nullable|sometimes|bail|present|filled|string|confirmed|current_password"
    "|hashed|encrypted|integer|numeric|array|boolean"
    r"|(?:min|max|size|digits|between|digits_between):[0-9,]{1,12}"
    "|(?:required_(?:if|unless|with|without)|same|different|exists|unique):[a-z_.,]{1,64})"
)
_FIELD_RULES = re.compile(rf"{_FIELD_RULE}(?:\|{_FIELD_RULE})*").fullmatch
_SCHEMES = frozenset(("basic", "bearer", "token", "apikey", "negotiate", "ntlm"))
_LINE_SCHEMES = frozenset(("digest", "hawk", "oauth", "signature", "aws4-hmac-sha256"))
# The words of a sentence about an option, for example "The --token option is required".
_PROSE = re.compile(
    "(?:(?:a|an|and|are|argument|as|at|by|can|cannot|does|flag|for|found|has|if|in|is|must"
    "|needs|not|of|on|options?|or|parameter|requires|the|to|value|was|when|will|with|without)"
    r"(?![A-Za-z0-9]))?[!-/:-@\[-`{-~]*"
).fullmatch
_STAYS = re.compile(
    r"(?:none|null|nil|undefined|true|false|\?)\.?|:(?-i:[a-z_]+)|%[a-z0-9_.]"
    r"|\{(?:[0-9]{1,2}|[a-z_.]+)\}|\$[0-9]{1,2}",
    _NO_CASE,
).fullmatch
_COUNTS = re.compile(r"(?:tokens|counts)\Z", _NO_CASE).search
_EMPTY = re.compile(r"\{\s*\}|\[\s*\]", re.ASCII).fullmatch
_NEXT_PAIR = re.compile(r"&|[,;](?=[A-Za-z0-9_.\-$%~\[\]\x80-\U0010ffff]+=)").search
_HEADER = re.compile(r"(cookies?)\Z|(x-api-key|x_api_key)\Z|authorization\Z", _NO_CASE).search
_ANY_WORD = re.compile("[A-Za-z0-9\x80-\U0010ffff]").search
_LETTER = re.compile("[A-Za-z]").search
_DIGIT = re.compile("[0-9]").search
# A command line writes a quote in a part as '\'' or as '"'"'.
_SHELL_QUOTE = re.compile(r"""'(?:\\'|"'")'""").match
_LINE_BREAK = re.compile(r"[\r\n]").search
_CLAVE = re.compile(r"clave\]?\Z", _NO_CASE).search
_PORT = re.compile(r":[0-9]{1,5}(?!\w)").match
_SLASH = re.compile(r"(?<!\\)\\+/").sub
# The letters before a text in Python code: b"x" and rb"x".
_PREFIX = re.compile("""[ \t]*(?:[bruf]|br|rb|fr|rf)(?=["'])""", re.IGNORECASE).match


class _Key(NamedTuple):
    """A key in a text, before the sign that the scan found."""

    name: str
    secret: Secret
    # The quote of the key with the backslashes before it.
    quote: str | None = None
    # White space comes between the key and the sign.
    is_spaced: bool = False
    # The character before a key with no quotes.
    before: str = ""


def filter_fields(text: str, parent: str, depth: int, rules: Rules) -> str:
    """Applies the key rules to free text.

    JSON text also gets the rules of jsontext.filter_keys(), which know the parent of a key.
    ``depth`` is the number of JSON strings around the text.
    """
    if rules.is_source or jsontext.is_escaped(text) or not jsontext.is_json(text):
        return _Scan(text, rules).run()
    scan = _Scan(jsontext.filter_keys(text, parent, False, depth, rules), rules)
    scan.json_end = jsontext.json_end(scan.source)
    return scan.run()


class _Scan:
    def __init__(self, text: str, rules: Rules) -> None:
        self.source = Source(text)
        self.edits = Edits(text)
        self.rules = rules
        # The end of the JSON at the start of the text.
        self.json_end = 0
        # True when the text has a parameter of an OAuth request.
        self._is_oauth: bool | None = None
        # The start and the end of the last value that _is_parameter() read, and True when
        # "&name=" comes after it.
        self._next_pair = (0, 0, False)
        # The end of the last value that the scan filtered. No key starts before it.
        self._floor = 0
        # No "key: value" before this index has a secret value.
        self._clear = 0
        # No ")" comes between a value and this index.
        self._no_close = 0
        # No "=" comes between a "Digest" header and this index.
        self._no_equal = 0
        # Each header value that starts before this index has [Filtered].
        self._header_clear = 0
        # The start and the end of the last text with no white space that _last_at() read, and
        # the index of its last "@".
        self._last_run: tuple[int, int, int | None] = (0, 0, None)
        # The last index that _string_at() read, and the quote of the text that has it.
        self._line_string = (0, "")

    def run(self) -> str:
        source = self.source
        text = source.text
        index = 0
        while (at := source.find(index, source.length, _SIGNS)) is not None:
            # After the limit, a read returns the rest of the text, and "::" and "==" jump over
            # it. So the check comes before each jump.
            if source.is_over():
                break
            after = source.at(at + 1)
            sign = text[at]
            if sign == ":":
                if after == ":":
                    index = at + source.run(at, _COLONS)
                    continue
                sign = ":=" if after == "=" else ":"
            elif after == ">":
                sign = "=>"
            elif after == "=":
                # "a == b" and "a === b" compare two values. But the value of "token==x" is
                # "=x".
                end = at + source.run(at, _EQUALS)
                if at == 0 or _is_space(text[at - 1]) or _is_space(source.at(end)):
                    index = end
                    continue
            index = at + len(sign)
            key = self._key(at, sign)
            value_end = None
            if key is not None:
                if self.rules.is_source:
                    prefix = _PREFIX(text, index)
                    index = prefix.end() if prefix else index
                if self._is_secret(key, sign, at, index):
                    if key.secret is UNCLEAR:
                        key = key._replace(secret=YES)
                    elif key.secret is RANDOM:
                        key = key._replace(secret=COMMON)
                    value_end = self._value(key, sign, index)
            if source.is_over():
                break
            if value_end is not None:
                self._floor = index = value_end
            elif after == "=":
                index = at + 1 + source.run(at + 1, _EQUALS)
        if source.is_over():
            # The rules did not read the text after the last sign.
            self.edits.replace(index, source.length, FILTERED)
        return self.edits.finish()

    def _back(self, end: int, chars: Chars) -> int:
        """The number of characters before the end, and not before the floor, in the list."""
        return self.source.back(self._floor, end, chars)

    def _key(self, sign_at: int, sign: str) -> _Key | None:
        """Reads the sensitive key that ends before the sign."""
        source = self.source
        space = self._back(sign_at, SPACES)
        end = sign_at - space
        if end <= self._floor:
            return None
        if source.at(end - 1) == ")":
            if sign == "=" and source.at(sign_at + 1) == "(":
                return self._column(end - 1)
            end -= 1
        if end > self._floor and _ALL_QUOTES.has(source.at(end - 1)):
            return self._quoted_key(end, space > 0, sign)
        if space and _LINE_BREAK(source.part(end, sign_at)):
            return None
        start = end - self._back(end, _NAME)
        name = source.part(start, end)
        if not name:
            return None
        rules = self.rules
        secret = rules.text_rule(name)
        # "access key: x" and "security code = x".
        if (
            secret is not YES
            and start > self._floor + 1
            and source.at(start - 1) == " "
            and name.lower() in ("key", "code", "number", "id")
        ):
            two = source.part(start - 1 - self._back(start - 1, _NAME), end)
            if len(two) <= _MAX_SHORT and rules.text_rule(two) is YES:
                name = two
                secret = YES
        if secret is not YES and "%5" in name:
            for code, char in (("%5B", "["), ("%5b", "["), ("%5D", "]"), ("%5d", "]")):
                name = name.replace(code, char)
            # Only a query and a form have these escapes.
            secret = rules.of_input().text_rule(name)
        if secret in (NO, RANDOM) and self._is_parameter(name, start, sign_at, sign):
            secret = rules.of_input().text_rule(name)
        if secret is NO:
            return None
        return _Key(name, secret, None, space > 0, source.at(start - 1))

    def _is_secret(self, key: _Key, sign: str, sign_at: int, at: int) -> bool:
        """Looks at the value of a key when the name does not tell enough.

        The value starts at or after the index ``at``.
        """
        source = self.source
        if self.rules.is_source and not self._is_source_secret(key, sign, sign_at, at):
            return False
        if sign == ":" and key.quote == '"' and at <= self.json_end:
            # filter_keys() knows the parent "errors" of
            # "password": ["The password is too short."].
            start = source.skip_space(at)
            is_valid, value = jsontext.decode(source.part(start, jsontext.value_end(source, start)))
            if is_valid and _is_message(value):
                return False
            if is_valid and key.secret is UNCLEAR:
                return facts.of(key.name).holds_secret(value)
        if key.secret not in (UNCLEAR, RANDOM):
            return True
        # The start of a value tells if it is random.
        start = source.skip_space(at)
        quote = _quote_at(source, start)
        start += len(quote or "")
        rest = source.text[start : start + _MAX_SHORT]
        stops = Chars(SPACE + _QUOTES) if quote is None else _ONE_QUOTE[quote[-1]]
        found = stops.others(rest)
        text = found.group() if found else ""
        if key.secret is RANDOM:
            if quote is not None and quote[0] == "\\":
                # In JSON text that is a JSON string, a backslash is before the last quote and
                # before "/".
                text = _SLASH("/", text).rstrip("\\")
            return facts.is_random(_first_value(text) if quote is None else text)
        return facts.of(key.name).is_secret_text(_first_value(text) if quote is None else text)

    def _is_source_secret(self, key: _Key, sign: str, sign_at: int, at: int) -> bool:
        """True when a sensitive key in a source line can have a secret.

        In token = request.token, the value is code.
        """
        source = self.source
        if key.quote is not None and any(char in key.name for char in "()$"):
            # The code between two texts, for example in "a" + token() + ":".
            return False
        if key.quote is not None and sign == ":":
            return _quote_at(source, source.skip_space(at)) is not None
        if key.quote is None:
            first = source.at(at)
            is_value = first and (first not in _SOURCE_STOPS or _is_code(source, at))
            if sign == "=" and not key.is_spaced and is_value:
                # Also in connect(token=token): the name can be the secret in a script.
                return True
            if sign == ":":
                # "password: hunter2" in a file that is not code. _prose() looks at the value.
                value = source.at(at + source.run(at, TABS))
                return is_alnum(value) or _quote_at(source, at) is not None
        if sign == "=>" and not self.rules.has_strong(key.name):
            return False
        return self._is_literal(key, sign, sign_at, at)

    def _is_literal(self, key: _Key, sign: str, sign_at: int, at: int) -> bool:
        """True when the value in a source line is a text.

        For example: token = "x" and connect("token=x").
        """
        source = self.source
        around = self._string_at(sign_at)
        value = source.skip_space(at)
        quote = _quote_at(source, value)
        if quote is not None:
            # In token.strip("="), the quote ends the text.
            return quote != around or (
                not key.is_spaced and is_alnum(source.at(value + len(quote)))
            )
        first = source.at(value)
        return bool(around) and sign != "=>" and bool(first) and first not in _SOURCE_STOPS

    def _string_at(self, index: int) -> str:
        """The quote of the text in the source line that has the index, or an empty text."""
        text = self.source.text
        at, quote = self._line_string
        while at < index:
            found = (_QUOTE_STOPS[quote] if quote else _ALL_QUOTES).others(text, at, index)
            at = found.end() if found else index
            if at < index:
                if text[at] == "\\":
                    at += 1
                else:
                    quote = "" if quote else text[at]
                at += 1
        self._line_string = (at, quote)
        return quote

    def _is_parameter(self, name: str, start: int, sign_at: int, sign: str) -> bool:
        """True when "code" or "key" before a sign is a parameter of a query or a form.

        For example: in "/login?code=x", in "code=x&state=y" and in the text of an OAuth
        request. In other texts, "code=card_declined" is the cause of an error.
        """
        if self.rules.is_input or not keys.is_code_or_key(name):
            return False
        source = self.source
        before = source.at(start - 1)
        if before in ("?", "&", "#") or (
            before == ";" and source.part(start - 5, start) == "&amp;"
        ):
            return True
        if sign == "=":
            begin, end, is_pair = self._next_pair
            # Many keys can have the same text after them. The scan reads it one time.
            if not begin <= sign_at + 1 <= end:
                begin = sign_at + 1
                end = begin + source.run_to(begin, _VALUE_STOPS)
                following = end + 1 + source.run(end + 1, _NAME)
                is_pair = source.at(end) == "&" and source.at(following) == "="
                self._next_pair = (begin, end, is_pair)
            if is_pair:
                return True
        return keys.is_code(name) and self._has_oauth()

    def _has_oauth(self) -> bool:
        if self._is_oauth is None:
            self._is_oauth = has_oauth(self.source.text)
        return self._is_oauth

    def _quoted_key(self, end: int, is_spaced: bool, sign: str) -> _Key | None:
        """Reads a key in quotes. ``end`` is the index after its last quote."""
        source = self.source
        char = source.at(end - 1)
        slashes = self._back(end - 1, SLASHES)
        name_end = end - 1 - slashes
        length = source.back(max(self._floor, name_end - _MAX_SHORT), name_end, _KEY_STOPS, False)
        start = name_end - length
        if (
            length == 0
            or start <= self._floor
            or source.at(start - 1) != char
            or self._back(start - 1, SLASHES) != slashes
        ):
            return None
        name = source.part(start, name_end)
        rules = self.rules
        # filter_keys() knows the parent of a key such as "code", and the fields of "session".
        # It reads only the keys in double quotes before a colon.
        is_json = end <= self.json_end and char == '"' and sign == ":"
        if is_json and rules.rule(name, "") in (COMMON, NOT_OBJECT):
            return None
        secret = rules.text_rule(name)
        if (
            secret in (NO, RANDOM)
            and not is_json
            and not rules.is_input
            and keys.is_code(name)
            and self._has_oauth()
        ):
            secret = rules.of_input().text_rule(name)
        if secret is NO:
            return None
        return _Key(name, secret, "\\" * slashes + char, is_spaced)

    def _column(self, end: int) -> _Key | None:
        """Reads the columns of a database error: "Key (user_id, token)=(5, x)".

        The key is sensitive when one of the columns is sensitive.
        """
        source = self.source
        length = source.back(max(self._floor, end - _MAX_SHORT), end, _PARENTHESES, False)
        if source.at(end - length - 1) != "(":
            return None
        for part in source.part(end - length, end).split(","):
            name = part.strip().strip('"')
            if self.rules.text_rule(name) is YES:
                return _Key(name, YES)
        return None

    def _value(self, key: _Key, sign: str, at: int) -> int | None:
        """Filters the value that starts at or after the index.

        It returns the end of the value, or None when the value stays.
        """
        source = self.source
        if sign == "=" and source.at(at) == "=" and _quote_at(source, at + 1) is not None:
            # token=="x"
            at += 1
        line = source.run(at, TABS)
        is_prose = key.quote is None and sign in (":", "=>")
        space = line if is_prose else source.run(at, SPACES)
        quote = _quote_at(source, at + space)
        if quote is not None:
            # "code: 'E1'" is prose, and "code = 'x'" is not.
            is_common = sign == "=" or (sign == ":" and key.quote is not None)
            if (key.secret is COMMON and not is_common) or (
                is_prose and self._is_parser_error(key, at)
            ):
                return None
            start = at + space + len(quote)
            if key.quote is None and self._closes(at + space, quote):
                return None
            end = _value_end(source, start, quote)
            if self._is_plain(start, end, quote) or (
                sign == "=>" and self._is_field_rule(start, end)
            ):
                return None
            return self._replace(start, self._nested_end(start, end, quote))
        if sign in (":", "=>"):
            if key.secret is COMMON:
                return None
            at += space
            if key.quote is not None:
                return self._json_value(key, key.quote, at)
            if sign == ":":
                return self._prose(key, at)
            # print_r() of PHP: "[password] => hunter@db.test".
            if not keys.is_password(key.name):
                return None
            login = self._login_end(key, at, self._bare_end(at, False))
            return None if login is None else self._replace(at, login)
        # In "password= user=ana", the password is empty.
        if (
            (sign == "=" and not key.is_spaced and line > 0)
            or line < space
            or (key.secret is COMMON and (sign != "=" or key.is_spaced))
        ):
            return None
        return self._assigned(key, at + line)

    def _nested_end(self, start: int, end: int, quote: str) -> int:
        """The end of a value, before a key that is in the value.

        In "password": "{"token": "x"}", the value has JSON text with no escapes. Its first
        quotes are the quotes of a key, so the scan must read this key.
        """
        source = self.source
        after = source.skip_space(end + len(quote))
        if source.at(after) != ":" or "{" not in (value := source.part(start, end)):
            return end
        key = value.rfind(quote)
        return end if key < 1 else start + key

    def _is_field_rule(self, start: int, end: int) -> bool:
        """True for 'password' => 'required|min:8' in the source lines of a frame."""
        return end - start < _MAX_SHORT and bool(_FIELD_RULES(self.source.part(start, end)))

    def _is_plain(self, start: int, end: int, quote: str) -> bool:
        """True for an empty text and for true, false or null in quotes.

        When more text touches the last quote, the value is not clear: ''x''.
        """
        source = self.source
        # In SQL, '' starts a text or is an empty text. _value_end() reads it as a quote in a
        # text.
        if quote == "'" and source.at(start) == "'":
            end = start
        if end >= source.length or end - start > 5 or not is_plain_text(source.part(start, end)):
            return False
        after = end + len(quote)
        space = source.run(after, SPACES)
        char = source.at(after + space)
        return not char or char in _AFTER_PLAIN or (space > 0 and char not in _AFTER_SPACE)

    def _closes(self, at: int, quote: str) -> bool:
        """True when the quote after a sign ends the text around the key.

        Then the value is empty: url="https://a.test/?token=" password="x". If the scan reads
        the quote as the start of a value, the value goes to the start of the next one, and the
        next secret stays.
        """
        source = self.source
        start = at + len(quote)
        char = source.at(start)
        if char and char not in _AFTER_EMPTY:
            return False
        end = _find_quote(source, start, quote, True)
        if end == start and end < source.length:
            # password="" has an empty value.
            return False
        is_inside = self._is_inside(at, quote)
        if end >= source.length:
            return is_inside
        if source.run(end, SLASHES) != len(quote) - 1:
            # This quote ends the text around both quotes.
            return is_inside and _ANY_WORD(source.part(start, end)) is None
        # The next quote starts a text when a sign or a space is before it.
        opens = source.at(end - 1) in _OPENS
        after = source.at(end + len(quote))
        if is_inside:
            return opens or is_alnum(after)
        return opens and bool(after) and after not in _CLOSES

    def _is_inside(self, at: int, quote: str) -> bool:
        """True when the last quote of the same form before the index starts a text."""
        source = self.source
        end = at
        mark = _ONE_QUOTE[quote[-1]]
        while (index := source.find_back(self._floor, end, mark)) is not None:
            slashes = self._back(index, SLASHES)
            start = index - slashes
            if slashes == len(quote) - 1:
                # The quote at the floor ends the value that the scan filtered.
                if self._floor > 0 and start == self._floor:
                    return False
                return start == 0 or source.at(start - 1) in _OPENS_TEXT
            end = start
        return False

    def _is_parser_error(self, key: _Key, at: int) -> bool:
        """ "Unexpected token: '}'" tells about the text that a parser reads."""
        return key.name.lower() == "token" and self.source.part(
            max(0, at - 17), at
        ).lower().endswith("expected token:")

    def _json_value(self, key: _Key, quote: str, at: int) -> int | None:
        """The value after a key in quotes and ":".

        A word with no quotes, such as null or active, tells nothing about a secret.
        """
        source = self.source
        if self._is_block(at):
            end = _block_end(source, at)
            if is_plain_value(source.part(at, end)):
                return None
            return self._replace(at, end, quote)
        end = at + source.run_to(at, _JSON_VALUE_STOPS)
        value = source.part(at, end)
        if not _DIGIT(value) or stays(key.name, value):
            return None
        return self._replace(at, end, quote)

    def _assigned(self, key: _Key, at: int) -> int | None:
        """The value after "="."""
        source = self.source
        if source.at(at) == "(":
            last = at + 1 + _MAX_SHORT * 4
            close = source.find(min(max(self._no_close, at + 1), last), last, _CLOSE)
            if close is None:
                self._no_close = last
            elif close > at + 1:
                cut = self._cut_end(key, close)
                if cut is not None:
                    return self._replace(at, cut)
                if source.part(at + 1, close) == FILTERED:
                    return None
                return self._replace(at + 1, close)
        if key.secret is YES and self._is_block(at):
            end = _block_end(source, at)
        else:
            is_parameter = key.before in ("?", "&", ";")
            end = self._bare_end(at, is_parameter)
            # "authorization=Basic x"
            following = end + source.run(end, BLANKS)
            if following > end and source.part(at, end).lower() in _SCHEMES:
                last = self._bare_end(following, is_parameter)
                end = last if self._is_token(following, last) else end
        value = source.part(at, end)
        if value.startswith(FILTERED + "@") and self._is_host(at + len(FILTERED) + 1):
            # "password=[Filtered]@db.test"
            return at + len(FILTERED)
        # "password=&user=ana@example.com"
        if value:
            has_none = _is_letters(value) and stays(key.name, value)
        else:
            has_none = source.at(at) in ("", "&")
        cut = None if has_none else self._cut_end(key, end)
        if cut is not None:
            return self._replace(at, cut)
        if value == FILTERED:
            return end
        if value.endswith(":") and self.rules.is_strong(value[:-1]):
            # "password=secret: hunter2"
            start = end + source.run(end, BLANKS)
            last = self._bare_end(start, False)
            end = last if _DIGIT(source.part(start, last)) else end
        return None if end == at or stays(key.name, value) else self._replace(at, end)

    def _prose(self, key: _Key, at: int) -> int | None:
        """The value after a key with no quotes and ":".

        The text is often prose, for example "password: Required". So the key must end with a
        strong word, and the value must have 6 or more characters with a letter and a digit. A
        token must have 16, because a parser writes "unexpected token: name1".
        """
        source = self.source
        header = self._header(key.name, at)
        if header is not None:
            start, end = header
            cut = self._cut_end(key, end)
            return self._replace(start, end if cut is None else cut)
        if self._is_block(at):
            # "session: { id: 5 }" tells about a session, and "token: { value: "x" }" has a
            # value.
            start = at + 1 + min(64, source.run(at + 1, SPACES))
            size = source.run(start, _OBJECT_NAME)
            colon = start + size
            inner = colon + (2 if source.at(colon + 1) == " " else 1)
            is_text = _quote_at(source, start) is not None or (
                1 <= size <= 64 and source.at(colon) == ":" and _quote_at(source, inner) is not None
            )
            return self._replace(at, _block_end(source, at)) if is_text else None
        # The port of a host: "http://my-secret:8200/v1". But "/prod/db/password: x" is a setting.
        is_port = key.before in ("/", "@") and _PORT(source.part(at - 1, at + 6)) is not None
        if is_port or at < self._clear:
            return None
        is_strong = self.rules.is_strong(key.name)
        if not is_strong and not (keys.is_password(key.name) and self._last_at(at) is not None):
            return None
        end = self._bare_end(at, False)
        login = self._login_end(key, at, end)
        if login is not None:
            return self._replace(at, login)
        if not is_strong:
            return None
        value = source.part(at, end)
        least = 16 if key.name.lower().endswith("token") else 6
        is_secret = len(value) >= least and bool(_DIGIT(value)) and bool(_LETTER(value))
        if not is_secret and len(value) >= 16:
            # No end of this value has a digit and a letter.
            self._clear = end
        # A value with [Filtered] has no other secret, for example
        # "token: password=[Filtered]".
        filtered = value.rfind(FILTERED)
        if filtered >= 0:
            self._clear = max(self._clear, at + filtered + 1)
            return None
        return self._replace(at, end) if is_secret and not stays(key.name, value) else None

    def _login_end(self, key: _Key, at: int, end: int) -> int | None:
        """The end of the value of a login after ":" or "=>": "passwd: hunter@db.test".

        The value that goes to ``end`` can be a part of it.
        """
        value = self.source.part(at, end)
        if value != FILTERED and (not value or _is_letters(value)) and stays(key.name, value):
            return None
        cut = self._cut_end(key, end)
        if cut is not None:
            return cut
        last = self._last_at(at)
        if last is None or last >= end or FILTERED in value:
            return None
        return last if self._is_host(last + 1) and not _DIGIT(value) else end

    def _cut_end(self, key: _Key, end: int) -> int | None:
        """The end of a password that has more text after ``end``: "passwd: a,b=c@db.test".

        A password can have a "," or an "&", so it goes to the last "@" before white space. The
        host stays. If no host comes after the "@", the "@" is a part of the password.
        """
        # A token has no "&", and the next parameter can have an "@":
        # "token=x&email=ana@b.test".
        if key.secret is not YES or (self.source.at(end) == "&" and not keys.is_password(key.name)):
            return None
        last = self._last_at(end)
        if last is None:
            return None
        return last if self._is_host(last + 1) else self._bare_end(last + 1, False)

    def _last_at(self, at: int) -> int | None:
        """The index of the last "@" in the text at the index that has no white space."""
        start, end, last = self._last_run
        if start <= at < end:
            return last if last is not None and last >= at else None
        text = self.source.text
        length = self.source.length
        last = None
        index = at
        while index < length:
            found = _RUN_STOPS.others(text, index)
            index = found.end() if found else length
            char = text[index : index + 1] or " "
            if char == "@":
                last = index
            elif char == "<":
                # The end of a tag: <a>password=abc</a><b>ana@b.test</b>
                if text[index + 1 : index + 2] == "/":
                    break
            elif not _ALL_QUOTES.has(char) or not self._has_more(index):
                # White space, or the end of a string: "password=abc","ana@b.test".
                break
            index += 1
        self.source.count(index - at)
        self._last_run = (at, index, last)
        return last

    def _is_host(self, at: int) -> bool:
        """True for the name or the number of a host.

        A capital is a part of a password: "@jUh.RMs".
        """
        text = self.source.text
        found = _HOST_CHARS.run(text, at, min(len(text), at + _MAX_HOST))
        host = found.group() if found else ""
        after = self.source.at(at + len(host))
        # "@db.test|x" is a part of a password.
        return (not after or after in _HOST_ENDS) and logins.is_host(host.rstrip("."))

    def _header(self, name: str, at: int) -> tuple[int, int] | None:
        """The secret of a header with a login, a cookie or a key.

        A value with no digit and fewer than 16 characters is prose, for example
        "Authorization: missing".
        """
        # The names come first, so that the scan does not read a value in vain.
        match = _HEADER(name)
        if match is None or at < self._header_clear:
            return None
        is_key = match.group(2) is not None
        source = self.source
        if source.at(at) == "[":
            # Go writes "Cookie:[a=b] X-Api-Key:[k1]".
            end = at + 1 + source.run_to(at + 1, _LIST_END)
            is_secret = "=" in source.part(at, end) or self._is_token(at + 1, end)
            return (at + 1, end) if is_secret and FILTERED not in source.part(at, end) else None
        end = at + source.run_to(at, _HEADER_STOPS)
        filtered = source.part(at, end).rfind(FILTERED)
        if filtered >= 0:
            self._header_clear = at + filtered + 1
            return None
        if match.group(1) is not None:
            last = end
            while source.at(last) == ";":
                pair = last + 1 + source.run(last + 1, BLANKS)
                pair_end = pair + source.run_to(pair, _HEADER_STOPS)
                if "=" not in source.part(pair, pair_end):
                    break
                last = pair_end
            has_pair = last > end or "=" in source.part(at, end)
            return (at, last) if has_pair or self._is_token(at, last) else None
        scheme = "" if is_key else source.part(at, end).lower()
        following = end + (0 if is_key else source.run(end, TABS))
        if scheme in _SCHEMES:
            end = following + source.run_to(following, _HEADER_STOPS)
            return (following, end) if self._is_token(following, end) else None
        if scheme in _LINE_SCHEMES:
            # The first parameter comes soon, so the scan reads the full line only when it
            # filters the line.
            last = following + _MAX_SHORT * 4
            sign = source.find(min(max(self._no_equal, following), last), last, _SIGN_OR_LINE)
            if sign is None:
                self._no_equal = last
                return None
            if source.at(sign) != "=":
                return None
            return following, following + source.run_to(following, _LINES)
        return (at, end) if self._is_token(at, end) else None

    def _is_token(self, start: int, end: int) -> bool:
        """True for a value of a header that is not a word."""
        value = self.source.part(start, end)
        return FILTERED not in value and (len(value) >= 16 or _DIGIT(value) is not None)

    def _bare_end(self, start: int, is_parameter: bool) -> int:
        """The end of a value with no quotes.

        A mark such as "," or ")" is a part of the value only before more text, and "&", "," or
        ";" is not a part of it before the next "key=".
        """
        source = self.source
        text = source.text
        length = source.length
        index = start
        while index < length:
            found = _BARE_STOPS.others(text, index)
            index = found.end() if found else length
            if index >= length:
                break
            char = text[index]
            if char == "[" and text.startswith(FILTERED, index):
                index += len(FILTERED)
                continue
            if char == "\\":
                following = index + source.run(index, SLASHES)
                after = source.at(following)
                if _is_space(after) or _ALL_QUOTES.has(after):
                    break
                index = following
                continue
            if (
                char in "<>"
                or char in SPACE
                or not self._has_more(index)
                or (char == "&" and is_parameter)
                or (char in "&,;" and self._is_next_key(index + 1))
            ):
                break
            index += 1
        source.count(index - start)
        return index

    def _has_more(self, index: int) -> bool:
        """True when a value can go on after the mark at this index."""
        return _MORE.has(self.source.at(index + 1))

    def _is_next_key(self, index: int) -> bool:
        """True when a key and "=" start at this index."""
        text = self.source.text
        found = _NAME.run(text, index, min(len(text), index + 65))
        size = found.end() - index if found else 0
        return 1 <= size <= 64 and self.source.at(index + size) == "="

    def _is_block(self, at: int) -> bool:
        """True for the start of an object or of a list, and not of [Filtered]."""
        return self.source.at(at) in ("{", "[") and not self.source.text.startswith(FILTERED, at)

    def _last_end(self, start: int, end: int) -> int:
        """The end of the value, or of a secret that starts in it and ends after it.

        In password=\\"secret="x", the first value has no end, and the quote that ends it starts
        the next secret.
        """
        source = self.source
        index = start
        while index <= end:
            at = source.find(index, end + 2, _SIGNS)
            if at is None:
                break
            # A sign after the value is a part of it only in user[token]=x and in "token": "x".
            mark = source.at(end)
            if at > end + 1 or (at == end + 1 and mark != "]" and not _ALL_QUOTES.has(mark)):
                break
            sign = ":" if source.at(at) == ":" else "=>" if source.at(at + 1) == ">" else "="
            index = at + len(sign)
            value = index + source.run(index, BLANKS)
            if value > end + 3:
                break
            quote = _quote_at(source, value)
            if quote is None and at < end:
                continue
            key = self._key(at, sign)
            if key is None or key.secret is not YES:
                continue
            if quote is None:
                end = max(end, self._bare_end(index, False)) if sign == "=" else end
                continue
            if self._closes(value, quote):
                continue
            last = _find_quote(source, value + len(quote), quote, False)
            if last == source.length and value < end:
                last = _find_quote(source, value + len(quote), quote, True)
                if last == source.length:
                    # Not the start of a string, for example the quote in "don't".
                    continue
            end = max(end, last)
        return end

    def _replace(self, start: int, end: int, quote: str = "") -> int:
        """Puts [Filtered] in place of the value.

        The quote goes around it, so that JSON text stays JSON text.
        """
        end = self._last_end(start, end)
        # After the limit, run() filters the rest of the text.
        if not self.source.is_over() and (quote or self.source.part(start, end) != FILTERED):
            self.edits.replace(start, end, f"{quote}{FILTERED}{quote}")
        return end


def _is_space(char: str) -> bool:
    """True for white space and for the end of the text."""
    return char in SPACE


def _is_letters(text: str) -> bool:
    return text.isalpha() and text.isascii()


def _is_code(source: Source, at: int) -> bool:
    """True for a percent code, for example "%40"."""
    return _PERCENT_CODE(source.part(at, at + 3)) is not None


def _quote_at(source: Source, index: int) -> str | None:
    """The quote at the index with the backslashes before it, or None.

    A quote in JSON text that is a string of other JSON text has one or more of them.
    """
    slashes = source.run(index, SLASHES)
    char = source.at(index + slashes)
    return source.part(index, index + slashes + 1) if _ALL_QUOTES.has(char) else None


def _is_message(value: Any) -> bool:
    """True for a message or a rule of a validation, and for a list of them."""
    if isinstance(value, str):
        return facts.is_message(value) or facts.is_short_message(value)
    return isinstance(value, list) and bool(value) and all(_is_message(item) for item in value)


def _first_value(text: str) -> str:
    """The value before the next "key=" and before the marks of a sentence.

    It is "bcrypt" in "password_type=bcrypt,user=ana".
    """
    match = _NEXT_PAIR(text)
    return (text[: match.start()] if match else text).rstrip(",;.)]}")


def has_oauth(text: str) -> bool:
    """True for a text with a parameter that comes with the "code" of an OAuth request."""
    return "grant_type" in text or "redirect_uri" in text or "code_verifier" in text


def is_plain_value(value: str) -> bool:
    """True for a value that is never a secret: a plain text, an empty list and object."""
    return is_plain_text(value) or _EMPTY(value) is not None


def is_plain_text(text: str) -> bool:
    """True for an empty text and for the text "true", "false" or "null"."""
    return not text or (len(text) < 6 and text.lower() in ("true", "false", "null"))


def stays(key: str, value: str) -> bool:
    """True for a value with no quotes that tells nothing.

    It is an empty value, a placeholder of a query or of a template, or a number of tokens.
    """
    # ":name" is a parameter in SQL, and ":s3cretPass" is a password.
    return (
        value == FILTERED
        or _STAYS(value) is not None
        or (is_digits(value) and _COUNTS(key) is not None)
    )


def _find_quote(source: Source, start: int, quote: str, is_two_end: bool) -> int:
    """The index of the quote that ends the string.

    The quote has the same number of backslashes as the quote at the start, and a quote in the
    string has more. A quote with fewer ends the string around this one. A string with no end
    goes to the end of the text.

    With ``is_two_end``, '' also ends the string: it is often the end of one string and the
    start of the next one.
    """
    length = source.length
    if source.is_over():
        return length
    text = source.text
    char = quote[-1]
    size = len(quote)
    stops = _QUOTE_STOPS[char]
    is_doubled = quote == "'" and not is_two_end
    index = start
    end = length
    while index < length:
        found = stops.others(text, index, length)
        index = found.end() if found else length
        slashes = source.run(index, SLASHES)
        at = index + slashes
        if source.at(at) == char:
            if slashes == 0 and is_doubled:
                # SQL writes a quote in a string two times.
                if source.at(at + 1) == "'":
                    index = at + 2
                    continue
                shell = _SHELL_QUOTE(text, at)
                if shell is not None:
                    index = shell.end()
                    continue
            if slashes % (2 * size) < size:
                end = at - min(size - 1, slashes)
                break
        index = at + 1
    source.count(end - start)
    return end


def _value_end(source: Source, start: int, quote: str) -> int:
    """The end of a secret in quotes.

    In 'it's x', a letter comes after the second quote, so that quote does not end the secret.
    The search for the next quote ends at '', because password='a'b can be there again and
    again.
    """
    size = len(quote)
    end = _find_quote(source, start, quote, False)
    slashes = source.run(end, SLASHES)
    if slashes < size - 1 and is_alnum(source.at(end + slashes + 1)):
        # In \\"hun"ter2\\", the second quote is a part of the secret.
        end = _find_quote(source, end + slashes + 1, quote, True)
    while is_alnum(source.at(end + size)) and source.run(end, SLASHES) == size - 1:
        following = _find_quote(source, end + size, quote, True)
        if following >= source.length or (quote == "'" and source.at(following + 1) == "'"):
            break
        end = following
    return end


def quote_end(source: Source, start: int) -> int:
    """The index after the string that starts with a quote.

    The quote can have backslashes before it.
    """
    quote = _quote_at(source, start)
    if quote is None:
        return start + 1
    first = start + len(quote)
    end = _value_end(source, first, quote)
    if source.at(first) in ("{", "["):
        # \"{"a":"x"}\": the quotes in the value have no backslash.
        end = max(end, _block_end(source, first))
    return min(source.length, end + len(quote))


def _block_end(source: Source, start: int) -> int:
    """The index after the object or the list.

    A block with no end goes to the end of the text.
    """
    depth = 0
    index = start
    while index < source.length:
        found = _BLOCK_STOPS.others(source.text, index, source.length)
        index = found.end() if found else source.length
        char = source.at(index)
        if not char:
            break
        if char in "{[":
            depth += 1
        elif char in "}]":
            depth = max(0, depth - 1)
            if depth == 0:
                source.count(index - start)
                return index + 1
        else:
            quote = _quote_at(source, index)
            if quote is None:
                index += source.run(index, SLASHES)
            else:
                size = len(quote)
                index = _find_quote(source, index + size, quote, False) + size
            continue
        index += 1
    source.count(source.length - start)
    return source.length


def filter_tags(text: str, rules: Rules) -> str:
    """Filters the text of an XML element with a strong name: <password>x</password>."""
    source = Source(text)
    edits = Edits(text)
    index = 0
    while (found := source.find(index, source.length, _LESS)) is not None:
        start = found + 1
        name_end = start + source.run(start, _NAME_OR_COLON)
        tag_end = name_end + source.run_to(name_end, _TAG_MARKS)
        value = tag_end + 1
        if source.is_over():
            break
        if name_end == start or source.at(tag_end) != ">":
            index = tag_end
            continue
        end = value + source.run_to(value, _LESS)
        if source.is_over():
            break
        index = end
        inner = source.part(value, end)
        if not inner or inner == FILTERED:
            continue
        name = source.part(start, name_end)
        close = f"</{name}"
        after = source.at(end + len(close))
        if (
            text.startswith(close, end)
            and after
            and after in ">\v" + SPACE
            and rules.has_strong(name)
            and rules.is_secret_pair(name, inner)
        ):
            edits.replace(value, end, FILTERED)
    if source.is_over():
        # The rule did not read the text after this index.
        edits.replace(index, source.length, FILTERED)
    return edits.finish()


def _is_secret_option(name: str, secret: Secret) -> bool:
    """True for "--password". "--key x" and "--code x" are usual, and "--clave x" is a password."""
    return secret is not NO and (secret is not COMMON or _CLAVE(name) is not None)


def filter_options(text: str, rules: Rules) -> str:
    """Filters the value of a command option with a sensitive name: "--password x".

    The rule for key=value reads "--password=x". A text about an option stays, for example
    "The --token option is required".
    """
    source = Source(text)
    edits = Edits(text)
    index = 0
    while (found := text.find("--", index)) >= 0:
        source.count(found - index)
        start = found + 2
        name_end = start + source.run(start, _NAME_OR_COLON)
        if source.is_over():
            break
        index = name_end
        name = source.part(start, index)
        # The character before the option, or before its quote.
        before = source.at(start - 3)
        quote = before if before in ('"', "'") else ""
        if (
            (before and not quote and _NAME.has(before))
            or not name
            or name[-1] in ".:"
            or not _is_secret_option(name, rules.text_rule(name))
        ):
            continue
        if quote and source.at(index) == "=":
            # '--password=a b'
            end = _find_quote(source, index + 1, quote, False)
            if source.is_over():
                break
            value = source.part(index + 1, end)
            if value and value != FILTERED and rules.is_secret_pair(name, value):
                edits.replace(index + 1, end, FILTERED)
            index = end
            continue
        begin = index + (1 if quote and source.at(index) == quote else 0)
        # "--password=>x" also has a value.
        sign = 2 if source.part(begin, begin + 2) == "=>" else 0
        space = sign + source.run(begin + sign, SPACES)
        at = begin + space
        if space == 0 or source.at(at) == "-":
            continue
        opening = _quote_at(source, at)
        value_start = at + len(opening or "")
        if opening is None:
            end = at + source.run_to(at, SPACES)
        else:
            end = _find_quote(source, value_start, opening, False)
        if source.is_over():
            break
        word = source.part(value_start, end)
        if rules.is_source and ((opening and begin > index) or not is_alnum(word[:1])):
            # The next argument of a call.
            continue
        if (
            word
            and word != FILTERED
            and (opening is not None or _PROSE(word) is None)
            and rules.is_secret_pair(name, word)
        ):
            edits.replace(value_start, end, FILTERED)
            index = end
    if source.is_over():
        # The rule did not read the text after this index.
        edits.replace(index, source.length, FILTERED)
    return edits.finish()

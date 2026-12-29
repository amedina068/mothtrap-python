"""The key rules for JSON text. The text can have no end, because the SDK or the app cut it."""

from __future__ import annotations

import json
import re
from typing import TYPE_CHECKING, Any, NoReturn

from mothtrap._scrub import facts, fields, keys
from mothtrap._scrub.secret import COMMON, NO, NOT_OBJECT, RANDOM, UNCLEAR, YES
from mothtrap._scrub.source import (
    FILTERED,
    SPACES,
    Chars,
    Edits,
    Source,
    is_alnum,
)

if TYPE_CHECKING:
    from mothtrap._scrub.rules import Rules

# The key that is next to "code" in the answer of an OAuth server.
STATE = "state"
# The maximum number of JSON strings in JSON strings. A deeper one becomes [Filtered]: each
# level can double the backslashes of the levels in it.
_MAX_STRING_DEPTH = 4
# The maximum number of parents that filter_keys() remembers.
_MAX_DEPTH = 512
# The maximum number of levels of JSON text that the rules read as objects and arrays.
_MAX_LEVELS = 128

_START = re.compile(r"\s*", re.ASCII).match
_ESCAPED_START = re.compile(r"[{\[][\s{\[]*\\", re.ASCII).match
_JSON_MARKS = Chars("\"'{}[]")
_BLOCK_MARKS = Chars('"{}[]')
_STRING_MARKS = Chars('\\"')
_LINE_STOPS = Chars("[],}\n\r\"'`\\")
_WORD_STOPS = Chars("[],}\n\r\"'`\\ \t\f")
_BRACKETS = re.compile(r"[\[{]").findall
_STATUS = re.compile("-*(?=[^0-9]{0,2}[0-9]).{1,3}", re.DOTALL).fullmatch
_ESCAPE = re.compile(r'\\(?:u0022|[\\"/nrt])')
_ESCAPES = {
    r"\\": "\\",
    r"\"": '"',
    r"\/": "/",
    r"\n": "\n",
    r"\r": "\r",
    r"\t": "\t",
    r"\u0022": '"',
}
_SURROGATE = re.compile(r"\\u[dD][89a-fA-F]").search


def _no_constant(_name: str) -> NoReturn:
    raise ValueError("NaN and Infinity are not JSON.")


def _read_float(text: str) -> float:
    value = float(text)
    if value in (float("inf"), float("-inf")):
        _no_constant(text)
    return value


_decoder = json.JSONDecoder(parse_constant=_no_constant, parse_float=_read_float)


def decode(text: str) -> tuple[bool, Any]:
    """The value of JSON text. The first item is False when the text is not JSON."""
    try:
        value = _decoder.decode(text)
        if _SURROGATE(text):
            # A half of a pair is not a character, so the event cannot have it.
            encode(value).encode()
    except (ValueError, RecursionError):
        return False, None
    if len(_BRACKETS(text)) > _MAX_LEVELS and _is_deep(value, _MAX_LEVELS):
        return False, None
    return True, value


def _is_deep(value: Any, levels: int) -> bool:
    if not isinstance(value, (dict, list)):
        return False
    items = value.values() if isinstance(value, dict) else value
    return levels == 0 or any(_is_deep(item, levels - 1) for item in items)


def encode(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"))


def is_json(text: str) -> bool:
    """True for a text that starts as a JSON object, a JSON array or a JSON string.

    An app that encodes JSON text two times makes a JSON string.
    """
    match = _START(text)
    start = match.end() if match else 0
    char = text[start : start + 1]
    if char == '"':
        source = Source(text)
        return source.at(source.skip_space(_string_end(source, start))) in ("", ":", ",")
    return char in ("{", "[") and not text.startswith(FILTERED, start)


def json_end(source: Source) -> int:
    """The index after the JSON at the start of the text.

    Other text can come after it, for example {"id":5} password="x". There, a quote is not a
    quote of JSON. The JSON can be many objects, for example one on each line.
    """
    depth = 0
    index = 0
    while index < source.length:
        found = _JSON_MARKS.others(source.text, index, source.length)
        index = found.end() if found else source.length
        char = source.at(index)
        if not char:
            break
        if char == '"':
            index = _string_end(source, index)
            continue
        if char == "'":
            # A quote after a sign of JSON starts a string.
            before = source.at(index - 1 - source.back(0, index, SPACES))
            is_start = before in (":", ",", "[", "{")
            index = fields.quote_end(source, index) if is_start else index + 1
            continue
        if char in "{[":
            depth += 1
        elif depth == 1:
            following = source.at(source.skip_space(index + 1))
            # user[token]=x and "user[token]" are keys.
            if source.at(index + 1) not in ('"', "=") and following not in ("", "{", "[", ","):
                source.count(index)
                return index + 1
            depth = 0
        else:
            depth = max(0, depth - 1)
        index += 1
    source.count(source.length)
    return source.length


def is_escaped(text: str) -> bool:
    """True for JSON text whose quotes have backslashes, for example {\\"session\\":\\"x\\"}.

    A tool that writes a JSON string with no quotes around it makes such a text. filter_keys()
    cannot read it.
    """
    return _ESCAPED_START(text) is not None


def filter_keys(text: str, parent: str, is_body: bool, depth: int, rules: Rules) -> str:
    """Applies the key rules to JSON text.

    Each "key": value with a sensitive key gets "key": "[Filtered]". The value can be a string,
    an object, an array or a scalar, and it can end at the end of the text.

    ``parent`` is the key that has the text. An array gives its own key to its items.
    ``is_body`` tells that the text is a request body, and each value of a sensitive key
    changes. Else null and the other values of fields.stays() stay. ``depth`` is the number of
    JSON strings around the text.
    """
    source = Source(text)
    if not is_body:
        # A body is JSON up to its end, also when it is not correct JSON.
        source.length = json_end(source)
    edits = Edits(text)
    # The parent, the rules and the start of each object and array around the index.
    outer: list[tuple[str, Rules, int]] = []
    too_deep = 0
    block_start = 0
    # The last key. It is the parent of the next object or array.
    last = parent
    states: set[int] | None = None
    is_oauth: bool | None = None
    index = 0
    while (found := source.find(index, source.length, _BLOCK_MARKS)) is not None:
        index = found
        char = text[index]
        if char in "{[":
            if len(outer) < _MAX_DEPTH:
                outer.append((parent, rules, block_start))
                rules = rules.under(last)
                parent = last
                block_start = index
            else:
                too_deep += 1
            index += 1
            continue
        if char != '"':
            if too_deep:
                too_deep -= 1
            elif outer:
                parent, rules, block_start = outer.pop()
                last = parent
            index += 1
            continue
        end = _string_end(source, index)
        colon = source.skip_space(end)
        if source.is_over():
            break
        quoted = source.part(index, end)
        if source.at(colon) != ":":
            filtered = _filter_string(quoted, last, depth, rules)
            if filtered is not None:
                edits.replace(index, end, filtered)
            index = end
            continue
        key = _key_text(quoted)
        # "a":="x" is not JSON, and its value is "x".
        sign = 1 if source.at(colon + 1) == "=" else 0
        start = source.skip_space(colon + 1 + sign)
        first = source.at(start)
        secret = rules.rule(key, parent)
        if secret in (NO, RANDOM) and not rules.is_input and keys.is_code(key):
            if is_oauth is None:
                is_oauth = fields.has_oauth(text)
            if is_oauth:
                secret = rules.of_input().rule(key, parent)
        if secret is RANDOM:
            item: Any = None
            if first == '"':
                # Many libraries write "/" as "\/".
                item = source.part(start, _string_end(source, start))[1:-1].replace("\\/", "/")
            elif first in ("{", "["):
                item = decode(source.part(start, value_end(source, start)))[1]
            if source.is_over():
                break
            secret = YES if facts.is_random_field(key, item) else NO
        if secret is UNCLEAR:
            has_state = False
            if keys.is_code(key):
                if states is None:
                    states = _objects_with_state(source)
                has_state = block_start in states
            is_secret = _holds_secret(source, start, first, facts.of(key, parent, has_state))
            if source.is_over():
                break
            secret = YES if is_secret else NO
        if secret is not NO and (secret is not NOT_OBJECT or first != "{"):
            end = _secret_end(source, start, sign == 1)
            if source.is_over():
                break
            value = source.part(start, end)
            is_scalar = first not in ('"', "{", "[") or not value
            # The status of an answer is not a code of one use.
            is_status = secret is COMMON and _STATUS(value) is not None
            is_kept = is_scalar and (is_status or not value or fields.stays(key, value))
            if (is_body or not is_kept) and not _is_plain(source, value, end, key, rules):
                edits.replace(start, end, f'"{FILTERED}"')
                index = max(end, start + 1)
                continue
        # The items of a list have the key of the list.
        if keys.is_index(key):
            last = parent
        else:
            last = key if len(key) <= keys.MAX_PARENT else ""
        index = colon + 1
    if source.is_over():
        # The rules did not read the text after this index.
        edits.replace(index, len(text), FILTERED)
    return edits.finish()


def _holds_secret(source: Source, start: int, first: str, found: facts.Facts) -> bool:
    if first == "{":
        is_secret = found.is_secret_object()
        if is_secret is not None:
            return is_secret
    value = source.part(start, value_end(source, start))
    is_valid, decoded = decode(value)
    if is_valid:
        return found.holds_secret(decoded)
    # A list or an object with no end is a secret.
    return first in ("[", "{") or found.is_secret_text(value.strip('"'))


def _secret_end(source: Source, start: int, is_assigned: bool) -> int:
    is_string = source.at(start) == '"'
    if is_assigned and is_string:
        end = fields.quote_end(source, start)
    else:
        end = value_end(source, start)
    # "a": "token": "x" is not JSON. There, the value is a key. In "a": b {"token":"x", the
    # value ends at the second quote of the key.
    while is_string or source.at(end) == '"':
        colon = source.skip_space(end if is_string else end + 1)
        following = source.skip_space(colon + 1)
        if source.at(colon) != ":" or source.at(following) != '"':
            break
        end = value_end(source, following)
    return end


def _objects_with_state(source: Source) -> set[int]:
    """The start of each object that has the key "state".

    filter_keys() calls it one time for a text, because "state" can come after "code".
    """
    objects: set[int] = set()
    outer: list[int] = []
    too_deep = 0
    block = 0
    index = 0
    while (found := source.find(index, source.length, _BLOCK_MARKS)) is not None:
        index = found + 1
        char = source.at(found)
        if char in "{[":
            if len(outer) < _MAX_DEPTH:
                outer.append(block)
                block = found
            else:
                too_deep += 1
        elif char != '"':
            if too_deep:
                too_deep -= 1
            elif outer:
                block = outer.pop()
        else:
            index = _string_end(source, found)
            if (
                _key_text(source.part(found, index)) == STATE
                and source.at(source.skip_space(index)) == ":"
            ):
                objects.add(block)
    return objects


def _is_plain(source: Source, value: str, end: int, key: str, rules: Rules) -> bool:
    """True for true, false, null and an empty value, also as a text in quotes.

    More text after the value is not JSON, so the value is then not clear. A word of the app
    filters each value.
    """
    if len(value) > 1 and value[0] == '"' and value[-1] == '"':
        is_plain = fields.is_plain_text(value[1:-1])
    else:
        is_plain = bool(value) and fields.is_plain_value(value)
    if not is_plain or rules.has_app_word(key):
        return False
    return source.at(source.skip_space(end)) in ("", ",", "}", "]")


def _filter_string(quoted: str, parent: str, depth: int, rules: Rules) -> str | None:
    """Scrubs the text in a JSON string that has its own quotes.

    It returns the new JSON string, or None when the text does not change.

    A text can write a backslash and a quote as \\u005c and \\u0022. The new JSON string has
    the short form, so many levels of JSON in JSON make it much longer than the text. Thus the
    depth and the length have a limit.
    """
    if "\\" not in quoted:
        return None
    is_valid, decoded = decode(quoted)
    is_closed = is_valid and isinstance(decoded, str)
    if not is_closed:
        decoded = _open_string(quoted[1:])
    if '"' not in decoded:
        return None
    if depth >= _MAX_STRING_DEPTH:
        return f'"{FILTERED}"'
    scrubbed = fields.filter_fields(decoded, parent, depth + 1, rules.under(parent))
    if scrubbed == decoded:
        return None
    text = encode(scrubbed)
    if len(text) > 4 * len(quoted) + 64:
        return f'"{FILTERED}"'
    return text if is_closed or _is_closed(quoted) else text[:-1]


def _is_closed(quoted: str) -> bool:
    """True when the last quote ends the string."""
    text = quoted[:-1]
    return len(quoted) > 1 and quoted[-1] == '"' and (len(text) - len(text.rstrip("\\"))) % 2 == 0


def _open_string(text: str) -> str:
    """Decodes the usual escapes of a string that is not valid.

    For example, the text of the string is cut. Another escape stays.
    """
    text = text[:-1] if _is_closed(text) else text
    return _ESCAPE.sub(lambda match: _ESCAPES[match.group()], text)


def _key_text(quoted: str) -> str:
    """The text of a JSON key, from the key with its quotes.

    A key that does not decode keeps its raw text.
    """
    if "\\" in quoted:
        is_valid, key = decode(quoted)
        if is_valid and isinstance(key, str):
            return key
    return quoted.strip('"')


def _string_end(source: Source, start: int) -> int:
    """The index after the JSON string that starts at the index.

    A string with no end goes to the end of the text.
    """
    length = source.length
    if source.is_over():
        return length
    index = start + 1
    while index < length:
        found = _STRING_MARKS.others(source.text, index, length)
        index = found.end() if found else length
        if source.at(index) == '"':
            index += 1
            break
        index += 2
    end = min(index, length)
    source.count(end - start)
    return end


def value_end(source: Source, start: int) -> int:
    """The index after the JSON value that starts at the index.

    An object or an array ends at its closing bracket, or at the end of the text. A scalar ends
    before ",", "}", "]" or white space. A value that is not JSON ends at the end of the line at
    the latest. The "]" of user[token] is a part of it.
    """
    char = source.at(start)
    if not char:
        return start
    if char == '"':
        return _string_end(source, start)
    if char in "{[":
        return _block_end(source, start)
    word = _scalar_end(source, start, True)
    following = source.skip_space(word)
    if (
        source.at(following) in ("", ",", "}", "]", '"')
        or "\n" in source.part(word, following)
        or fields.stays("", source.part(start, word))
    ):
        return word
    # "password": two words is not JSON.
    return _scalar_end(source, start, False)


def _block_end(source: Source, start: int) -> int:
    depth = 0
    index = start
    while index < source.length:
        found = _BLOCK_MARKS.others(source.text, index, source.length)
        index = found.end() if found else source.length
        char = source.at(index)
        if char == '"':
            index = _string_end(source, index)
            continue
        if char in ("{", "["):
            depth += 1
        elif char:
            depth = max(0, depth - 1)
            if depth == 0:
                source.count(index - start)
                return index + 1
        index += 1
    source.count(source.length - start)
    return source.length


def _scalar_end(source: Source, start: int, is_word: bool) -> int:
    """The index after a value with no quote at its start.

    ``is_word`` tells that the value ends at white space, and not only at the end of the line.
    """
    stops = _WORD_STOPS if is_word else _LINE_STOPS
    index = start
    opened = 0
    while index < source.length:
        found = stops.others(source.text, index, source.length)
        index = found.end() if found else source.length
        char = source.at(index)
        if not char:
            break
        before = source.at(index - 1) if index > start else ""
        if char == "[":
            opened += 1
        elif char == "]" and opened:
            opened -= 1
        elif char == '"' and before:
            after = source.at(index + 1)
            if before == "=" and after not in ("", ",", "}", "]"):
                # a="b c" is one value.
                index = fields.quote_end(source, index)
                continue
            # a"b is one value, and a "b" is a value and a key.
            if SPACES.has(before) or not is_alnum(after):
                break
        elif char in "'`\\":
            if index == start or before == "=":
                index = fields.quote_end(source, index)
                continue
        else:
            break
        index += 1
    end = min(index, source.length)
    source.count(end - start)
    return end

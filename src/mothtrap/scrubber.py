"""Removes secrets before the event leaves the app.

The rules have the default rules of the Mothtrap server, and tests/filter-cases.json has the
cases of the server. The rules of version 0.5.0 that find more also stay, so the SDK also
filters some values that the server keeps.

The rules look for credentials: passwords, tokens, keys, cookies, the logins of a URL, private
keys and card numbers. The secret becomes [Filtered], and the text around it stays. An email
address also becomes [Filtered], but not in the user. A name and a phone number stay.

The package ``mothtrap._scrub`` has the rules. Each rule takes a time that grows in proportion
to the length of the text.
"""

from __future__ import annotations

import copy
import functools
from collections.abc import Callable, Iterable, Mapping
from typing import Any, TypeVar

from mothtrap import _logger
from mothtrap._scrub import facts
from mothtrap._scrub.rules import Rules
from mothtrap._scrub.secret import NO, RANDOM, UNCLEAR
from mothtrap._scrub.source import FILTERED, Budget
from mothtrap.serializer import CutText

__all__ = ["FILTERED", "Scrubber"]

_V = TypeVar("_V")


def _safe(method: Callable[..., _V]) -> Callable[..., _V]:
    """Filters the full value when a rule fails. The event must still go out."""

    @functools.wraps(method)
    def scrub(self: Scrubber, value: Any, *args: Any, **options: Any) -> Any:
        try:
            return method(self, value, *args, **options)
        except _logger.time_limits:
            raise
        except Exception:
            return dict.fromkeys(value, FILTERED) if isinstance(value, dict) else FILTERED

    return scrub


class Scrubber:
    """Applies the rules to each place of an event.

    ``extra_words`` are more words of the app. ``allow`` has the keys that the default key rules
    do not filter. The rules for a text still apply to their values.
    """

    def __init__(self, extra_words: Iterable[str] = (), allow: Iterable[str] = ()) -> None:
        # The rules for the data that the app writes.
        self._data = Rules(extra_words, allow)
        # None: no limit. Only a scrubber for one event has a limit.
        self._budget: Budget | None = None
        # The rules for a query, a body and the headers.
        self._input = self._data.of_input()
        # The frames of one app have the same source lines in many events.
        self._line = functools.lru_cache(maxsize=4096)(self._data.for_source().text)

    def for_user(self) -> Scrubber:
        """A scrubber for the user. There, a phone number with "+" is not a card number."""
        scrubber = copy.copy(self)
        scrubber._data = self._data.for_user()
        return scrubber

    def for_event(self) -> Scrubber:
        """A scrubber for one event. It has a limit for the work on all the texts together.

        After the limit, a text becomes [Truncated]. So no text goes out before the rules read it.
        """
        return self._with_budget(Budget())

    def for_request(self) -> tuple[Scrubber, Scrubber]:
        """The scrubbers for the request of one event and for its body. Each has its own limit."""
        return self._with_budget(Budget(Budget.REQUEST)), self._with_budget(Budget(Budget.BODY))

    def _with_budget(self, budget: Budget) -> Scrubber:
        scrubber = copy.copy(self)
        scrubber._budget = budget
        scrubber._data = self._data.with_budget(budget)
        scrubber._input = self._input.with_budget(budget)
        return scrubber

    def is_sensitive(self, key: str, parent: str = "") -> bool:
        """True when the name of the key tells that its value is a secret.

        For some names, only the value tells it: see ``is_secret()``. ``parent`` is the key of
        the outer dict.
        """
        return self._data.rule(key, parent) not in (NO, RANDOM, UNCLEAR)

    def is_secret(self, key: str, value: Any) -> bool:
        """True when the value of this key is a secret.

        "token_type" with the value "bearer" is not a secret, and with a random value it is one.
        """
        found = self._data.rule(key, "")
        if found is RANDOM:
            return facts.is_random_field(key, value)
        if found is UNCLEAR:
            return facts.of(key).holds_secret(value)
        return self.is_sensitive(key)

    @_safe
    def scrub_deep(self, value: Any, parent: str = "") -> Any:
        """Applies the key rules to the keys and the text rules to the texts, at all depths.

        A text with JSON also gets the key rules on its keys. ``parent`` is the key that has the
        value.
        """
        rules = self._data.under(parent) if parent else self._data
        return rules.deep(value, parent)

    @_safe
    def scrub_query(self, value: Any) -> Any:
        """Scrubs a query that is a dict or a list."""
        return self._input.query_fields(value)

    @_safe
    def scrub_input(self, value: Any) -> Any:
        """Does the work of ``scrub_deep()`` for the input of a request.

        There, a "code" is a code of one use, and a key can be a secret.
        """
        return self._input.fields_of_body(value)

    @_safe
    def scrub_tags(self, tags: Mapping[Any, Any]) -> dict[Any, Any]:
        return {key: self._data.entry(str(key), value) for key, value in tags.items()}

    @_safe
    def scrub_context(self, value: Any, name: str) -> Any:
        return self._data.context(name, value)

    def scrub_contexts(self, contexts: Mapping[Any, Any]) -> dict[Any, Any]:
        return {name: self.scrub_context(value, name) for name, value in contexts.items()}

    def for_fields(self, values: Mapping[Any, Any]) -> Callable[[Any, Any], Any]:
        """The rules for each value of an object and its key. The client can choose the order."""
        read = self._data.reader(values)

        def scrub(_: Scrubber, value: Any, key: Any) -> Any:
            return read(key, value)

        return functools.partial(_safe(scrub), self)

    @_safe
    def scrub_headers(self, headers: Mapping[Any, Any]) -> dict[Any, Any]:
        """Applies the key rules to the headers.

        The value of a header with a login or a cookie becomes [Filtered], and "Referer" and
        "Origin" get the rules for a URL.
        """
        return self._input.headers(headers)

    @_safe
    def scrub_cookies(self, cookies: Any) -> Any:
        """Filters the value of each cookie. An empty value stays."""
        if not isinstance(cookies, dict):
            return self._input.deep(cookies)
        return {name: value if value == "" else FILTERED for name, value in cookies.items()}

    @_safe
    def scrub_crumb(self, data: Any) -> Any:
        """Applies the key rules to the data of a breadcrumb.

        The field "url" gets the rules for a URL, and "http.query" the rules for a query.
        """
        return self._data.crumb(data)

    @_safe
    def scrub_text(self, text: str) -> str:
        """Applies the text rules to free text, for example an exception message."""
        return self._data.text(text)

    @_safe
    def scrub_id(self, text: str) -> str:
        """The rules for a text, with no rule for card numbers. An id can have 13 to 19 digits."""
        return self._data.user_id(text)

    @_safe
    def scrub_line(self, text: str) -> str:
        """Applies the text rules to a source line of a frame.

        Code tells little about a secret, so only a value in quotes after a name such as
        "password" is one.
        """
        if type(text) is CutText:
            return self._data.for_source().text(text)
        budget = self._budget
        return self._line(text) if budget is None else budget.read(text, lambda: self._line(text))

    @_safe
    def scrub_url(self, url: str, transaction: str = "") -> str:
        """Scrubs a URL: its login, the parts of its path, its query and its fragment.

        ``transaction`` can be the template of the route, for example "GET /reset/{token}".
        Then the name of a parameter tells if a part of the path is a secret.
        """
        return self._input.url(url, transaction)

    @_safe
    def scrub_path(self, url: str) -> str:
        """Applies the text rules to a path. A long part that is like a token goes away."""
        return self._input.path(url)

    @_safe
    def scrub_query_string(self, query: str) -> str:
        """Applies the key rules to the names and the text rules to the values of a query."""
        return self._input.query(query)

    @_safe
    def scrub_body(self, body: str, form: bool = False) -> str:
        """Scrubs a request body that is a string.

        JSON text, also cut JSON text, gets the key rules on its keys. A form body or k=v pairs
        get the rules for a query. Another text with a word such as "password" can have its
        secret in a form that no rule reads, for example CSV. Then no part of it goes out.
        """
        return self._input.body(body, form)

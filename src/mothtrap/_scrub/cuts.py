"""The rules for a text that the SDK cut."""

from __future__ import annotations

import re
from collections.abc import Callable

from mothtrap._scrub.source import FILTERED
from mothtrap.serializer import CUT_MARGIN, TRUNCATED, CutText, cut

_BASE64_URL = "abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789_-."
_JWT_START = re.compile(r"\beyJ[A-Za-z0-9_\-]", re.ASCII).search


def scrub_cut(text: CutText, rule: Callable[[str], str]) -> str:
    """Applies a rule to the text from before the cut, and then cuts it again."""
    limit = len(text)
    out = rule(text.source)
    if out == TRUNCATED:
        return out
    if text.is_full:
        return str(cut(out, limit))
    token = _JWT_START(out, len(out.rstrip(_BASE64_URL)))
    if token is not None:
        out = out[: token.start()] + FILTERED
    # The source also has an end inside a value. The rules do not know a part of a secret at
    # the end, for example of a card number, so the last characters do not go out. But the text
    # up to the last [Filtered] has no open secret.
    known = out.rfind(FILTERED) + len(FILTERED) if FILTERED in out else 0
    return out[: min(limit - 3, max(len(out) - CUT_MARGIN, known))] + "..."

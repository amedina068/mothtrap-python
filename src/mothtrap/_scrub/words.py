"""The look for a sensitive word in a body that is only text.

A text such as CSV can have a secret in a form that no rule reads. Then a word such as
"password" is the only sign of it.
"""

from __future__ import annotations

import re

# A body has 64 KB or less. Only an event of the app can have a longer one.
_MAX_LENGTH = 100_000

# A short word is also in usual words, for example "compass", so the name must end with it. "ssn"
# and "dsn" are in "classname" and "kidsname", where a vowel follows.
_SENSITIVE = re.compile(
    r"pass_?(?:w(?:or)?d|phrase|code)|pwd|secret|token|auth|bearer|jwt|contrase|credential|cookie"
    r"|(?:api|access|private|encryption|license)_?key|sess(?:ion|id)|[cx]srf|credit_?card"
    r"|c(?:ard|c)_?number|cv[cv]|[ds]sn(?:url|enc|id|[^aeiou]|$)|signature"
    r"|(?:access|otp|security|verification|recovery)_?code"
    r"|(?:^|[^a-z])(?:[ds]sn|(?:o_?tp|p_?in|s_?id|sig)(?:[^a-z]|$)|(?:db)?pass$)|^clave$",
    re.MULTILINE,
).search
# Usual words that contain a sensitive word.
_USUAL = re.compile(
    r"author(?!i[sz]|.{0,6}(?:otp|pin|sid|sig|pass|clave))"
    r"|(?:token|session)s?_?(?:count|limit|lifetime|minutes|seconds)(?=]|$)|boarding_pass$"
    r"|(?:authentic(?:ity)?(?!a)|possession(?:s(?!e|i[dg]|sn))?"
    r"|secretar(?:y|ies|iats?|ias?|ios?)(?![a-z])"
    r"|(?<![a-z])assess(?=id(?![a-z])))(?!.{0,4}clave)",
    re.MULTILINE,
).sub
# The end of a part of a name: userPin and DBPass are user_pin and db_pass.
_WORD_ENDS = (
    re.compile(r"[a-z0-9](?=[A-Z])|[A-Z](?=[A-Z][a-z])").sub,
    re.compile(r"[a-z](?=[A-Z])").sub,
)
_SPACES = str.maketrans("- ", "__")


def has_sensitive_word(text: str) -> bool:
    """True for a text that has a word such as "password"."""
    text = text[:_MAX_LENGTH]
    lines = "\n".join(split(r"\g<0>_", text).translate(_SPACES).lower() for split in _WORD_ENDS)
    return _SENSITIVE(_USUAL("*", lines)) is not None

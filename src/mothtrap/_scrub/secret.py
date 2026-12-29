"""What the key rules tell about a key."""

from __future__ import annotations

import enum


class Secret(enum.Enum):
    # The value stays. The text rules still apply to it.
    NO = 0
    # Only a word such as "code" matches. In a text, "code: 5" is prose.
    COMMON = 1
    # The word "code" or "key" in the data that the app writes. Only a random text is a secret.
    RANDOM = 5
    # The value tells if it is a secret. Facts reads it.
    UNCLEAR = 2
    # The value becomes [Filtered], but the rules look at each field of an object.
    NOT_OBJECT = 3
    YES = 4


# Python 3.10 reads a member of an enum slowly, and the rules read them for each key.
NO = Secret.NO
COMMON = Secret.COMMON
RANDOM = Secret.RANDOM
UNCLEAR = Secret.UNCLEAR
NOT_OBJECT = Secret.NOT_OBJECT
YES = Secret.YES

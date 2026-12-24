"""Tells if the garbage collector runs on the current thread.

Until Python 3.11, the collector can run inside the C code of
``ContextVar.set()``. It then runs each ``__del__`` of the app. If one of them
logs and the SDK also calls ``ContextVar.set()``, the first call continues with
memory that is free, and the interpreter crashes. The variable of the first call
can be one of the app. Thus the SDK sets no context variable in a collection.

From Python 3.12, the collector runs only between two bytecodes.
"""

from __future__ import annotations

import gc
import sys
from collections.abc import Callable
from typing import Any

from mothtrap._marks import first_ident

# The id of the thread that collects now, or 0. Only one collection runs at a time.
_thread = [0]


def _on_collection(
    phase: str,
    info: dict[str, Any],
    # Defaults, because the globals of a module can be gone at the exit.
    thread: list[int] = _thread,
    get_ident: Callable[[], int] = first_ident,
) -> None:
    thread[0] = get_ident() if phase == "start" else 0


if sys.version_info < (3, 12) and sys.implementation.name == "cpython":
    gc.callbacks.append(_on_collection)


def is_collecting() -> bool:
    """True inside a collection of this thread, where ``ContextVar.set()`` is not safe."""
    return _thread[0] == first_ident()

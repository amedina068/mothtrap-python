"""Repairs the SDK in a child process after a fork.

A fork copies each lock in the state that it has at that moment, but it does
not copy the other threads. If another thread holds a lock, no thread of the
child releases it, and the first capture of the child waits forever. Thus each
object with a lock gets a new one in the child, before the app runs again.
"""

from __future__ import annotations

import os
import weakref
from typing import Protocol


class Forkable(Protocol):
    def after_fork(self) -> None: ...


_tracked: weakref.WeakSet[Forkable] = weakref.WeakSet()


def track(item: Forkable) -> None:
    """Calls ``item.after_fork()`` in each child, while the item is alive."""
    _tracked.add(item)


def _after_fork_in_child() -> None:
    for item in list(_tracked):
        try:
            item.after_fork()
        except Exception:
            pass


if hasattr(os, "register_at_fork"):  # Windows has no fork.
    os.register_at_fork(after_in_child=_after_fork_in_child)

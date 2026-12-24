"""A value for each thread, also when gevent replaces the threads after the import.

With ``gunicorn --preload``, gevent replaces the threads by greenlets after
``init()``. All the greenlets run in one native thread, so a ``threading.local()``
from before gives them one common value. The background thread is a greenlet too.
Its mark "the SDK works now" is then the mark of the full app. Thus the key here is
``threading.get_ident()``, and each call reads the function again.
"""

from __future__ import annotations

import threading
import weakref
from typing import Generic, TypeVar

from mothtrap import _fork

T = TypeVar("T")

# The function from before a later patch. A native thread that runs since then has its
# mark with this id.
first_ident = threading.get_ident


def is_current(thread: threading.Thread) -> bool:
    """True when the call comes from this thread."""
    return thread.ident in (threading.get_ident(), first_ident())


class Marks(Generic[T]):
    """A weak reference for each thread or greenlet. It has no lock, so it never waits."""

    def __init__(self) -> None:
        self._refs: dict[int, weakref.ref[T]] = {}
        _fork.track(self)

    def after_fork(self) -> None:
        # The other threads are gone, but a new thread can get the id of one of them.
        own = (threading.get_ident(), first_ident())
        self._refs = {ident: ref for ident, ref in self._refs.items() if ident in own}

    def get(self) -> T | None:
        ref = self._refs.get(threading.get_ident())
        if ref is None and threading.get_ident is not first_ident:
            ref = self._refs.get(first_ident())
        return None if ref is None else ref()

    def set(self, value: T) -> weakref.ref[T] | None:
        """Sets the value and returns the old reference. The caller keeps ``value`` alive."""
        ident = threading.get_ident()
        old = self._refs.get(ident)
        self._refs[ident] = weakref.ref(value)
        return old

    def restore(self, old: weakref.ref[T] | None) -> None:
        if old is None:
            self._refs.pop(threading.get_ident(), None)
        else:
            self._refs[threading.get_ident()] = old

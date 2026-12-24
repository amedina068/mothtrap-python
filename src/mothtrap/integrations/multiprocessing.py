"""Sends the events of a ``multiprocessing`` child before the child ends.

A child of ``fork`` and of ``forkserver`` ends with ``os._exit()``, so Python calls no
exit handler of ``atexit`` in it. ``multiprocessing`` calls its own finalizers, and the
SDK adds one. ``multiprocessing`` also catches an exception of the child and does not
call ``sys.excepthook``. Thus the SDK captures it around ``Process.run()``.

The SDK does nothing when the app does not import ``multiprocessing``. When a child
starts, the module is there.
"""

from __future__ import annotations

import sys
from typing import Any

from mothtrap import _fork

_registered = False


class _Child:
    def after_fork(self) -> None:
        # The app can import multiprocessing after init(). This hook runs in the child
        # before multiprocessing calls its own hooks.
        connect()


_child = _Child()
_fork.track(_child)


def connect() -> None:
    """Prepares each later child. In a child, it prepares the end of this process."""
    global _registered
    if "multiprocessing" not in sys.modules:
        return
    from multiprocessing import context, process, util

    if not _registered:
        _registered = True
        util.register_after_fork(_child, _start_child)
        # A child of spawn does not call the function above. Python calls this empty one.
        spawn: Any = getattr(context, "SpawnProcess", None)
        if hasattr(spawn, "_after_fork"):
            spawn._after_fork = staticmethod(_start_child)
    if process.parent_process() is not None:
        # The child calls init() itself.
        util.Finalize(None, _end_child, exitpriority=1)


def _start_child(_: _Child | None = None) -> None:
    """Runs in each child, before ``Process.run()``."""
    from multiprocessing import process, util

    child: Any = process.current_process()
    run = child.run

    def run_and_capture() -> None:
        try:
            run()
        except BaseException as error:
            _capture(error)
            raise

    child.run = run_and_capture
    util.Finalize(None, _end_child, exitpriority=1)


def _capture(error: BaseException) -> None:
    from mothtrap.api import get_client

    if isinstance(error, (KeyboardInterrupt, SystemExit)):
        return
    client = get_client()
    if client is not None and client.options.register_error_handlers:
        client.capture_exception(error, mechanism={"type": "multiprocessing", "handled": False})


def _end_child() -> None:
    """Sends the queued events, and does not close the SDK.

    On Python 3.12 and earlier, ``multiprocessing`` calls this before it waits for the
    threads of the child, and these threads can still capture. The SDK does not wait for
    them here: a thread can wait for a later finalizer, for example of a queue.
    """
    from mothtrap.api import _shutdown

    _shutdown(close=False)

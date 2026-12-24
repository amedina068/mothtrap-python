"""The current outage of Mothtrap, for all the child processes of a worker."""

from __future__ import annotations

import mmap
import os
import struct
import time
from typing import Any


class SharedOutage:
    """A worker can start one child process for each task.

    A child that waits for Mothtrap at its end makes the tasks slow, and the next child
    does not know about it. Thus only the first child of an outage waits.
    """

    def __init__(self) -> None:
        self._memory: mmap.mmap | None = None

    def share(self) -> None:
        if self._memory is None and hasattr(os, "fork"):
            # The children of a fork see the same memory.
            self._memory = mmap.mmap(-1, 8)

    def finish_child(self, client: Any) -> None:
        """Sends the last events of a child that ends with ``os._exit()``."""
        if client is None or not client.has_unsent:
            return
        is_known = self._is_active()
        limit = 0.0 if is_known else client.options.shutdown_timeout
        is_flushed = client.flush_before_exit(limit)
        # The queue is also empty when the SDK dropped the events at the start of an outage.
        if is_flushed and not client.is_paused:
            self._set(0.0)
        elif not is_known:
            self._set(client.options.outage_pause)

    def _set(self, seconds: float) -> None:
        if self._memory is not None:
            until = time.monotonic() + seconds if seconds else 0.0
            self._memory[:] = struct.pack("d", until)

    def _is_active(self) -> bool:
        if self._memory is None:
            return False
        return bool(struct.unpack("d", self._memory[:])[0] > time.monotonic())

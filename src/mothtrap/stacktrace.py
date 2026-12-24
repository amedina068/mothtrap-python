"""Builds the frames of an exception or of the current stack, newest first.

PROTOCOL.md, section 10: each frame has the function that holds its line.
A Python traceback already names each frame that way.
"""

from __future__ import annotations

import inspect
import linecache
import logging
import operator
import os
import sys
import sysconfig
import threading
import traceback
from collections import deque
from collections.abc import Mapping
from itertools import compress, repeat
from types import FrameType, TracebackType
from typing import Any

from mothtrap import _logger
from mothtrap.options import Options
from mothtrap.serializer import cut, serialize

MAX_FRAMES = 250
MAX_VARS = 50
# The frame, "found", repeat(), found.pop and the argument of getrefcount() have the dict.
_DICT_REFERENCES = 5
_SDK_DIR = os.path.dirname(os.path.abspath(__file__))


def _library_paths() -> tuple[str, ...]:
    paths: set[str] = set()
    for name in ("stdlib", "platstdlib"):
        try:
            value = sysconfig.get_paths().get(name)
        except _logger.time_limits:
            raise
        except Exception:
            value = None
        if value:
            paths.add(os.path.normpath(value) + os.sep)
    version = f"python{sys.version_info.major}.{sys.version_info.minor}"
    for prefix in (sys.base_prefix, sys.base_exec_prefix):
        if prefix:
            paths.add(os.path.join(os.path.normpath(prefix), "lib", version) + os.sep)
    return tuple(sorted(paths))


_LIBRARY_PATHS = _library_paths()


def is_library_path(path: str) -> bool:
    """True for a frame of the standard library or of an installed package."""
    if not path or path.startswith("<"):
        return True
    normal = os.path.normpath(path)
    parts = normal.split(os.sep)
    if "site-packages" in parts or "dist-packages" in parts:
        return True
    return normal.startswith(_LIBRARY_PATHS)


class StacktraceBuilder:
    def __init__(self, options: Options) -> None:
        self.options = options
        self._sys_paths = sorted(
            {os.path.normpath(os.path.abspath(path)) + os.sep for path in sys.path if path},
            key=len,
            reverse=True,
        )
        root = options.project_root
        self._root = os.path.normpath(root) + os.sep if root else None

    def from_traceback(self, tb: TracebackType | None) -> list[dict[str, Any]]:
        found = list(traceback.walk_tb(tb))
        found.reverse()
        return self._frames(found)

    def from_current_stack(self) -> list[dict[str, Any]]:
        """The frames of the current call stack, with no frame of the SDK."""
        frame: FrameType | None = sys._getframe(1)
        while frame is not None and _is_sdk_frame(frame):
            frame = frame.f_back
        if frame is None:
            return []
        return self._frames(list(traceback.walk_stack(frame)))

    def from_record(self, record: logging.LogRecord) -> list[dict[str, Any]]:
        """The frame of a log call, or the full stack when the call has ``stack_info``.

        It gives no frame when another thread made the record, for example with a
        ``QueueListener``.
        """
        frame: FrameType | None = sys._getframe(1)
        while frame is not None and (
            frame.f_lineno != record.lineno or frame.f_code.co_filename != record.pathname
        ):
            frame = frame.f_back
        if frame is None:
            return []
        stack = traceback.walk_stack(frame) if record.stack_info else [(frame, record.lineno)]
        return self._frames(list(stack))

    def _frames(self, found: list[tuple[FrameType, int]]) -> list[dict[str, Any]]:
        """Builds the frames. It cuts the list first, because a frame costs time."""
        return [self.frame(frame, lineno) for frame, lineno in limit_frames(found)]

    def frame(self, frame: FrameType, lineno: int | None) -> dict[str, Any]:
        out: dict[str, Any] = {}
        function = function_name(frame)
        if function:
            out["function"] = cut(function, 1024)
        module = frame.f_globals.get("__name__")
        module = module if isinstance(module, str) else ""
        if module:
            out["module"] = cut(module, 256)
        filename = frame.f_code.co_filename or "<unknown>"
        abs_path = filename if filename.startswith("<") else os.path.abspath(filename)
        out["file"] = cut(self.relative_path(abs_path), 1024)
        out["abs_path"] = cut(abs_path, 1024)
        explicit = self.in_app(module, abs_path)
        if lineno is not None and lineno >= 1:
            out["line"] = lineno
            # Only an in-app frame gets source lines. With no explicit rule,
            # the SDK decides locally that a library frame is not in-app. It
            # does not send this local decision as in_app.
            local_in_app = explicit if explicit is not None else not is_library_path(abs_path)
            if local_in_app:
                context = self.context(abs_path, lineno, frame.f_globals)
                if context:
                    out["context"] = context
        if explicit is not None:
            out["in_app"] = explicit
        if self.options.include_frame_vars:
            variables = self.variables(frame)
            if variables:
                out["vars"] = variables
        return out

    def relative_path(self, path: str) -> str:
        """The path relative to the project root, or to its folder in sys.path."""
        if path.startswith("<"):
            return path
        normal = os.path.normpath(path)
        if self._root and normal.startswith(self._root) and not is_library_path(normal):
            return normal[len(self._root) :]
        for prefix in self._sys_paths:
            if normal.startswith(prefix):
                return normal[len(prefix) :]
        return normal

    def context(self, path: str, lineno: int, module_globals: dict[str, Any]) -> dict[str, Any]:
        count = self.options.context_lines
        if count <= 0 or path.startswith("<"):
            return {}
        try:
            lines = linecache.getlines(path, module_globals)
        except _logger.time_limits:
            raise
        except Exception:
            return {}
        if not lines or lineno > len(lines):
            return {}
        index = lineno - 1
        context: dict[str, Any] = {"line": _clean(lines[index])}
        pre = [_clean(line) for line in lines[max(0, index - count) : index]]
        post = [_clean(line) for line in lines[index + 1 : index + 1 + count]]
        if pre:
            context["pre"] = pre
        if post:
            context["post"] = post
        return context

    def in_app(self, module: str, path: str) -> bool | None:
        """The ``in_app`` value of the explicit rule of the app, or None.

        The SDK sends ``in_app`` only when the app set an explicit rule
        (PROTOCOL.md, section 10). An exclude entry wins over an include
        entry. A frame that matches no entry gets None, and the server
        applies its own rule.
        """
        include = self.options.in_app_include
        exclude = self.options.in_app_exclude
        if any(_matches(module, path, rule) for rule in exclude):
            return False
        if any(_matches(module, path, rule) for rule in include):
            return True
        return None

    def variables(self, frame: FrameType) -> dict[str, Any]:
        out: dict[str, Any] = {}
        try:
            items = list(frame_locals(frame).items())
        except _logger.time_limits:
            raise
        except Exception:
            return out
        for count, (name, value) in enumerate(items):
            if count >= MAX_VARS:
                out["..."] = "[more variables]"
                break
            out[cut(str(name), 200)] = serialize(value, max_depth=3)
        return out


def frame_locals(frame: FrameType) -> Mapping[str, Any]:
    """The local variables of a frame.

    Before Python 3.13, a frame keeps the dict of its last ``f_locals``. The dict can have
    the exception, and the exception has the frame. This cycle holds the memory of the app
    until the garbage collector runs, so this function removes the variables from the dict.

    The function of the frame can still run. Python writes its variables again at the next
    ``locals()``. The names of ``exec()`` are only in the dict, so they stay.
    """
    found = frame.f_locals
    # In a module or a class, the dict is the real namespace, and not a copy.
    if sys.version_info >= (3, 13) or not frame.f_code.co_flags & inspect.CO_OPTIMIZED:
        return found
    out = dict(found)
    # After a trace or a profile function, Python writes the dict back to the variables.
    if (
        sys.gettrace() is None
        and sys.getprofile() is None
        and threading.getprofile() is None
        and frame.f_trace is None
    ):
        code = frame.f_code
        names = (*code.co_varnames, *code.co_cellvars, *code.co_freevars)
        # With more references, the app has the dict, because it called locals(). Only C code
        # runs between the count and the removal, so no other thread can run there.
        is_free = map(operator.eq, map(sys.getrefcount, repeat(found)), repeat(_DICT_REFERENCES))
        deque(map(found.pop, compress(names, is_free), repeat(None)), maxlen=0)
    return out


def function_name(frame: FrameType) -> str:
    """The qualified name of the function of a frame, for example ``Cart.total``.

    Python 3.11 and later give ``co_qualname``. On Python 3.10, the SDK adds
    the class of ``self`` or ``cls`` when the frame has one.
    """
    code = frame.f_code
    qualname = getattr(code, "co_qualname", None)
    if isinstance(qualname, str):
        return qualname
    name = code.co_name
    try:
        if code.co_argcount > 0 and code.co_varnames[0] in ("self", "cls"):
            owner = frame_locals(frame).get(code.co_varnames[0])
            if owner is not None:
                # Not isinstance(): it loads a lazy object of Django.
                cls = owner if issubclass(type(owner), type) else type(owner)
                return f"{cls.__name__}.{name}"
    except _logger.time_limits:
        raise
    except Exception:
        pass
    return name


def limit_frames(frames: list[Any]) -> list[Any]:
    """The newest 200 and the oldest 50 frames of a long stack, as the server keeps them."""
    return frames if len(frames) <= MAX_FRAMES else frames[:200] + frames[-50:]


def _clean(text: str) -> str:
    return cut(text.rstrip("\r\n"), 1024)


def _matches(module: str, path: str, rule: str) -> bool:
    if os.sep in rule or rule.startswith("."):
        return path.startswith(os.path.abspath(rule))
    return module == rule or module.startswith(rule + ".")


def _is_sdk_frame(frame: FrameType) -> bool:
    # The wrapper of the logging integration has the file name of the module logging.
    if str(frame.f_globals.get("__name__", "")).split(".", 1)[0] == "mothtrap":
        return True
    filename = frame.f_code.co_filename
    return bool(filename) and os.path.abspath(filename).startswith(_SDK_DIR + os.sep)

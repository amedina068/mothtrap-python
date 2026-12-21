"""Reads the commit of HEAD from the git files. It runs no shell command."""

from __future__ import annotations

import os
import re

SHORT_SHA_LENGTH = 7
_SHA = re.compile(r"^[0-9a-f]{40}$")


def commit(project_root: str | None) -> str | None:
    """The full SHA of HEAD, or None when the folder has no readable git data."""
    if not project_root:
        return None
    try:
        git_dir = _git_dir(project_root)
        if git_dir is None:
            return None
        head = _read(os.path.join(git_dir, "HEAD"))
        if head is None:
            return None
        if _SHA.match(head):
            return head
        if not head.startswith("ref: "):
            return None
        ref = head[5:].strip()
        common = _common_dir(git_dir)
        for folder in (git_dir, common):
            value = _read(os.path.join(folder, *ref.split("/")))
            if value is not None and _SHA.match(value):
                return value
        return _packed_ref(common, ref)
    except Exception:
        return None


def short_commit(project_root: str | None) -> str | None:
    sha = commit(project_root)
    return sha[:SHORT_SHA_LENGTH] if sha else None


def _git_dir(root: str) -> str | None:
    path = os.path.join(root, ".git")
    if os.path.isdir(path):
        return path
    if os.path.isfile(path):
        # A worktree or a submodule: the file has "gitdir: <path>".
        text = _read(path)
        if text and text.startswith("gitdir:"):
            target = text[7:].strip()
            if os.path.isabs(target):
                return target
            return os.path.normpath(os.path.join(root, target))
    return None


def _common_dir(git_dir: str) -> str:
    text = _read(os.path.join(git_dir, "commondir"))
    if not text:
        return git_dir
    return text if os.path.isabs(text) else os.path.normpath(os.path.join(git_dir, text))


def _packed_ref(git_dir: str, ref: str) -> str | None:
    text = _read(os.path.join(git_dir, "packed-refs"), limit=4 * 1024 * 1024)
    if text is None:
        return None
    for line in text.splitlines():
        parts = line.strip().split(" ", 1)
        if len(parts) == 2 and parts[1] == ref and _SHA.match(parts[0]):
            return parts[0]
    return None


def _read(path: str, limit: int = 4096) -> str | None:
    try:
        with open(path, encoding="utf-8") as handle:
            return handle.read(limit).strip()
    except (OSError, UnicodeDecodeError):
        return None

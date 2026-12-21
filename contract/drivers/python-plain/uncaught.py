"""Raises an exception that no code catches. The exception_basic scenario runs it."""

from __future__ import annotations

import os

import mothtrap


def contract_fail(message: str) -> None:
    raise RuntimeError(message)


mothtrap.init(
    url=os.environ.get("MOTHTRAP_URL"),
    key=os.environ.get("MOTHTRAP_SERVER_KEY"),
    logging_breadcrumb_level=None,
)
contract_fail("contract exception_basic")

"""A helper module that the in_app_rule scenario excludes from the in-app code."""

from __future__ import annotations


def in_app_helper_fail() -> None:
    raise RuntimeError("contract in_app_rule")

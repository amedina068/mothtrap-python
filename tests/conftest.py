"""Shared fixtures. Each test gets a clean global client and clean scopes."""

from __future__ import annotations

import json
import os
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest

import mothtrap
from mothtrap.integrations import excepthook
from mothtrap.integrations import logging as logging_integration
from mothtrap.scope import get_global_scope

ROOT = Path(__file__).resolve().parent.parent
PROTOCOL_DIR = Path(os.environ.get("MOTHTRAP_PROTOCOL_DIR", ROOT / ".mothtrap-protocol"))
SCHEMA = PROTOCOL_DIR / "protocol" / "ingest-v1.schema.json"
SERVER_KEY = "mts_0123456789abcdef0123456789abcdef"


@pytest.fixture(autouse=True)
def clean_state() -> Iterator[None]:
    saved = {
        name: value
        for name, value in os.environ.items()
        if name.startswith(("MOTHTRAP_", "RUSTYBAR_"))
    }
    for name in saved:
        os.environ.pop(name)
    get_global_scope().clear()
    with mothtrap.isolation_scope():
        yield
    mothtrap.close(0.5)
    excepthook.uninstall()
    logging_integration.uninstall()
    get_global_scope().clear()
    os.environ.update(saved)


@pytest.fixture
def memory() -> mothtrap.MemoryTransport:
    return mothtrap.MemoryTransport()


@pytest.fixture
def sdk(memory: mothtrap.MemoryTransport) -> mothtrap.MemoryTransport:
    """The global client with a memory transport, the default options and no hooks."""
    mothtrap.init(
        transport=memory,
        release="shop@1.0.0",
        register_error_handlers=False,
        logging_breadcrumb_level=None,
    )
    return memory


def events(memory: mothtrap.MemoryTransport) -> list[dict[str, Any]]:
    assert mothtrap.flush(5.0)
    return memory.events


def only_event(memory: mothtrap.MemoryTransport) -> dict[str, Any]:
    found = events(memory)
    assert len(found) == 1, found
    return found[0]


def schema() -> dict[str, Any] | None:
    if not SCHEMA.exists():
        return None
    value: dict[str, Any] = json.loads(SCHEMA.read_text(encoding="utf-8"))
    return value

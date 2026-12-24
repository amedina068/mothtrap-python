"""The Python SDK of Mothtrap, the self-hosted error tracker.

Start it with ``mothtrap.init()``. README.md gives the options and the
integrations.
"""

from mothtrap._version import PROTOCOL, SDK_NAME, VERSION
from mothtrap.api import (
    add_breadcrumb,
    capture_event,
    capture_exception,
    capture_message,
    close,
    flush,
    get_client,
    init,
    last_event_id,
    set_context,
    set_extra,
    set_fingerprint,
    set_level,
    set_tag,
    set_tags,
    set_transaction,
    set_user,
)
from mothtrap.client import Client
from mothtrap.options import Options
from mothtrap.scope import (
    Scope,
    bind_scope,
    get_current_scope,
    get_global_scope,
    isolation_scope,
    new_scope,
)
from mothtrap.transport import MemoryTransport, SendResult, Transport

__version__ = VERSION

__all__ = [
    "PROTOCOL",
    "SDK_NAME",
    "VERSION",
    "Client",
    "MemoryTransport",
    "Options",
    "Scope",
    "SendResult",
    "Transport",
    "__version__",
    "add_breadcrumb",
    "bind_scope",
    "capture_event",
    "capture_exception",
    "capture_message",
    "close",
    "flush",
    "get_client",
    "get_current_scope",
    "get_global_scope",
    "init",
    "isolation_scope",
    "last_event_id",
    "new_scope",
    "set_context",
    "set_extra",
    "set_fingerprint",
    "set_level",
    "set_tag",
    "set_tags",
    "set_transaction",
    "set_user",
]

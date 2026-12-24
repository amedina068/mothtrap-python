"""The options of the SDK. README.md lists each option."""

from __future__ import annotations

import ipaddress
import logging
import os
import re
import socket
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass, field, fields
from typing import TYPE_CHECKING, Any, Literal
from urllib.parse import urlsplit

from mothtrap._git import short_commit

if TYPE_CHECKING:
    from mothtrap.transport import Transport

Event = dict[str, Any]
Hint = dict[str, Any]
BeforeSend = Callable[[Event, Hint], "Event | None"]
BeforeBreadcrumb = Callable[[dict[str, Any], Hint], "dict[str, Any] | None"]
RequestBodyPolicy = Literal["never", "small", "always"]
Pattern = str | re.Pattern[str]
Patterns = Iterable[Pattern] | Pattern
ExceptionRule = type[BaseException] | str

DEFAULT_HEADERS = (
    "Accept",
    "Accept-Language",
    "Content-Type",
    "Content-Length",
    "Host",
    "Origin",
    "Referer",
    "User-Agent",
    "X-Request-Id",
    "X-Forwarded-For",
)

# The size limit of the queue, as JSON.
MAX_QUEUE_BYTES = 10 * 1024 * 1024
# The length of an outage pause.
OUTAGE_PAUSE_SECONDS = 60.0

REQUEST_BODY_POLICIES = ("never", "small", "always")

_FALSE = {"", "0", "false", "no", "off"}


@dataclass(frozen=True)
class Options:
    """The options of one client. Make them with ``mothtrap.init()``."""

    url: str | None = None
    key: str | None = field(default=None, repr=False)
    enabled: bool = True
    environment: str = "production"
    release: str | None = None
    dist: str | None = None
    server_name: str | None = None
    sample_rate: float = 1.0
    before_send: BeforeSend | None = None
    before_breadcrumb: BeforeBreadcrumb | None = None
    ignore_exceptions: tuple[ExceptionRule, ...] = ()
    ignore_messages: tuple[Pattern, ...] = ()
    ignore_transactions: tuple[Pattern, ...] = ()
    ignore_loggers: tuple[Pattern, ...] = ()
    min_level: str | int | None = None
    tags: Mapping[str, object] = field(default_factory=dict)
    max_breadcrumbs: int = 50
    send_user_email: bool = False
    send_user_name: bool = False
    send_user_ip: bool = False
    send_exception_properties: bool = False
    in_app_include: tuple[str, ...] = ()
    in_app_exclude: tuple[str, ...] = ()
    project_root: str | None = None
    context_lines: int = 5
    include_frame_vars: bool = False
    attach_stacktrace: bool = False
    request_body: RequestBodyPolicy = "never"
    request_headers: tuple[str, ...] = ()
    scrub: bool = True
    scrub_fields: tuple[str, ...] = ()
    scrub_allow: tuple[str, ...] = ()
    timeout: float = 5.0
    max_retries: int = 3
    max_retry_wait: float = 10.0
    compress: bool = True
    max_queue_size: int = 500
    max_queue_bytes: int = MAX_QUEUE_BYTES
    outage_pause: float = OUTAGE_PAUSE_SECONDS
    shutdown_timeout: float = 2.0
    register_error_handlers: bool = True
    logging_breadcrumb_level: int | str | None = logging.INFO
    logging_event_level: int | str | None = None
    asyncio_task_errors: bool = True
    debug: bool = False
    logger: Callable[[str], None] | None = None
    transport: Transport | None = None
    sdk_name: str | None = None
    integrations: tuple[str, ...] = ()
    deprecated_env: tuple[str, ...] = ()
    # The log lines about the wrong values. The client writes them, because it has a log.
    problems: tuple[str, ...] = ()

    def __post_init__(self) -> None:
        if self.request_body not in REQUEST_BODY_POLICIES:
            raise ValueError("The option request_body must be never, small or always.")

    def allowed_headers(self) -> frozenset[str]:
        """The header names that the SDK sends, in lowercase."""
        return frozenset(name.lower() for name in (*DEFAULT_HEADERS, *self.request_headers))

    def safe_dict(self) -> dict[str, Any]:
        """The options with the key hidden, for a log or a debug page."""
        values = {item.name: getattr(self, item.name) for item in fields(self)}
        if values.get("key"):
            values["key"] = "[Filtered]"
        return values


# The value of ``enabled`` when the app does not give it. None is not this value: it turned
# the SDK off before MOTHTRAP_ENABLED existed, for example enabled=settings.get("X").
UNSET: Any = object()


def build_options(**values: Any) -> Options:
    """Makes the options from the arguments of ``init()`` and the environment.

    An argument that is ``None`` reads its environment variable. The SDK
    reads ``MOTHTRAP_URL``, ``MOTHTRAP_KEY``, ``MOTHTRAP_ENVIRONMENT`` and
    ``MOTHTRAP_RELEASE``, and the old ``RUSTYBAR_*`` names as a fallback. It also
    reads ``MOTHTRAP_ENABLED`` and ``MOTHTRAP_DEBUG``.
    """
    known = {item.name for item in fields(Options)} - {"deprecated_env", "problems"}
    unknown = sorted(set(values) - known)
    if unknown:
        raise TypeError("Unknown Mothtrap options: " + ", ".join(unknown) + ".")

    deprecated: list[str] = []
    problems: list[str] = []
    enabled, debug = values.get("enabled", UNSET), values.get("debug")

    def text(name: str) -> str | None:
        value = values.get(name)
        if value is None:
            return None
        return str(value).strip() or None

    def text_or_env(name: str, env: str) -> str | None:
        if values.get(name) is not None:
            return text(name)
        return _env(env, deprecated)

    project_root = text("project_root") or _guess_project_root()
    release = text_or_env("release", "RELEASE") or short_commit(project_root)

    out: dict[str, Any] = {name: value for name, value in values.items() if value is not None}
    out.update(
        url=text_or_env("url", "URL"),
        key=text_or_env("key", "KEY"),
        environment=text_or_env("environment", "ENVIRONMENT") or "production",
        release=release,
        enabled=_switch(enabled, "MOTHTRAP_ENABLED", True),
        debug=_switch(UNSET if debug is None else debug, "MOTHTRAP_DEBUG", False),
        project_root=project_root,
        server_name=text("server_name") or _hostname(),
        dist=text("dist"),
        sample_rate=max(0.0, min(1.0, float(values.get("sample_rate", 1.0) or 0.0))),
        max_breadcrumbs=max(0, min(100, int(values.get("max_breadcrumbs", 50)))),
        context_lines=max(0, min(5, int(values.get("context_lines", 5)))),
        max_retries=max(0, int(values.get("max_retries", 3))),
        max_queue_size=max(1, int(values.get("max_queue_size", 500))),
        max_queue_bytes=max(1, int(values.get("max_queue_bytes", MAX_QUEUE_BYTES))),
        outage_pause=max(1.0, float(values.get("outage_pause", OUTAGE_PAUSE_SECONDS))),
        ignore_exceptions=_items(values.get("ignore_exceptions")),
        ignore_messages=_items(values.get("ignore_messages")),
        ignore_transactions=_items(values.get("ignore_transactions")),
        ignore_loggers=_items(values.get("ignore_loggers")),
        in_app_include=_strings(values.get("in_app_include")),
        in_app_exclude=_strings(values.get("in_app_exclude")),
        request_headers=_strings(values.get("request_headers")),
        scrub_fields=_strings(values.get("scrub_fields")),
        scrub_allow=_names("scrub_allow", values.get("scrub_allow"), problems),
        send_exception_properties=_flag(values, "send_exception_properties", False, problems),
        asyncio_task_errors=_flag(values, "asyncio_task_errors", True, problems),
        integrations=_strings(values.get("integrations")),
        deprecated_env=tuple(deprecated),
        problems=tuple(problems),
    )
    # None is a valid value for these two: it turns the part off.
    for name in ("logging_breadcrumb_level", "logging_event_level"):
        if name in values:
            out[name] = values[name]
    return Options(**out)


def _env(name: str, deprecated: list[str]) -> str | None:
    """Reads MOTHTRAP_<name>, else the old name RUSTYBAR_<name>."""
    value = os.environ.get("MOTHTRAP_" + name, "").strip()
    if value:
        return value
    value = os.environ.get("RUSTYBAR_" + name, "").strip()
    if value:
        deprecated.append("RUSTYBAR_" + name)
        return value
    return None


def _switch(value: object, env: str, default: bool) -> bool:
    """An option that is on or off. With no value, it reads its environment variable."""
    if value is UNSET:
        value = os.environ.get(env, "").strip() or default
    return value.strip().lower() not in _FALSE if isinstance(value, str) else bool(value)


def _flag(values: dict[str, Any], name: str, default: bool, problems: list[str]) -> bool:
    """An option that takes only true or false. The text "false" is not one of them."""
    value = values.get(name)
    if value is None or isinstance(value, (bool, int)):
        return default if value is None else bool(value)
    problems.append(
        f"The option {name} must be True or False. Its type is {type(value).__name__}. "
        "The SDK ignores the option."
    )
    return default


def _names(name: str, value: Any, problems: list[str]) -> tuple[str, ...]:
    """The key names of an option, with one line for each value that is not a text."""
    items = value.split(",") if isinstance(value, str) else _items(value)
    problems.extend(
        f"The option {name} has a value that is not a text. Its type is {type(item).__name__}. "
        "The SDK ignores this value."
        for item in items
        if not isinstance(item, str)
    )
    return _strings(items)


def _items(value: Any) -> tuple[Any, ...]:
    """The values of an option that takes one value or a list. ``Rules`` finds the wrong ones."""
    if value is None:
        return ()
    if isinstance(value, (str, bytes, type, re.Pattern)):
        return (value,)
    try:
        return tuple(value)
    except Exception:
        return (value,)


def _strings(value: str | Iterable[str] | None) -> tuple[str, ...]:
    if value is None:
        return ()
    if isinstance(value, str):
        value = value.split(",")
    return tuple(item.strip() for item in value if isinstance(item, str) and item.strip())


def _hostname() -> str | None:
    try:
        return socket.gethostname() or None
    except Exception:
        return None


def _guess_project_root() -> str | None:
    try:
        return os.getcwd()
    except OSError:
        return None


_INVALID_URL = (
    "The URL is not valid. Set MOTHTRAP_URL to the base URL of the server, "
    "for example https://errors.example.com."
)


def url_problem(url: str) -> str | None:
    """Returns why the SDK must not send to the URL, or None when it is safe.

    The URL must start with https://, or with http:// for an internal host.
    The URL must have no user info. PROTOCOL.md, section 2, "The scheme".
    """
    try:
        parts = urlsplit(url)
        host = parts.hostname
        has_user = parts.username is not None or parts.password is not None
    except ValueError:
        return _INVALID_URL
    if not parts.scheme or not host:
        return _INVALID_URL
    if has_user:
        return "The URL has user info. Remove the user name and the password from MOTHTRAP_URL."
    scheme = parts.scheme.lower()
    if scheme == "https":
        return None
    if scheme == "http" and is_internal_host(_raw_host(parts.netloc)):
        return None
    return (
        "The URL must start with https://. The SDK accepts http:// only for an internal "
        "host: localhost, a name with no dot, *.test, *.internal, *.local, *.localhost, "
        "or a loopback or private IP address."
    )


def _raw_host(netloc: str) -> str:
    """The host of a netloc as text, with the brackets of an IPv6 address."""
    host = netloc.rsplit("@", 1)[-1]
    if host.startswith("["):
        end = host.find("]")
        return host[: end + 1] if end != -1 else host
    return host.split(":", 1)[0]


_NUMBER_LABEL = re.compile(r"^(0x[0-9a-f]*|[0-9]+)$")
_NAME = re.compile(r"^[a-z0-9_-]+(\.[a-z0-9_-]+)*$")
_INTERNAL_V4 = tuple(
    ipaddress.IPv4Network(network)
    for network in ("127.0.0.0/8", "10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16")
)


def is_internal_host(host: str) -> bool:
    """Tells if the host is internal, so that http:// is safe for it.

    The check reads the URL text only. It does no DNS lookup.

    - Names: localhost, a name with no dot (a Docker Compose service), and a
      name that ends in .localhost, .test, .internal or .local.
    - IPv4: 127.0.0.0/8, 10.0.0.0/8, 172.16.0.0/12 and 192.168.0.0/16.
    - IPv6: ::1, fc00::/7, and an IPv4-mapped address of the IPv4 list.

    A link-local address (169.254.0.0/16, fe80::/10) is not internal, because
    cloud metadata services use it.
    """
    host = host.lower()
    if host.startswith("[") and host.endswith("]"):
        return _internal_ipv6(host[1:-1])
    absolute = host.endswith(".")
    if absolute:
        host = host[:-1]
    labels = host.split(".")
    last = labels[-1]
    # Some HTTP clients read 0x7f000001, 2130706433 and 127.1 as IPv4
    # addresses. Thus a host with a number as its last label must be an IPv4
    # address in the dotted-decimal form, or it is refused.
    if _NUMBER_LABEL.match(last):
        if absolute:
            return False
        try:
            address = ipaddress.IPv4Address(host)
        except ValueError:
            return False
        return _internal_ipv4(address)
    if not _NAME.match(host):
        return False
    if len(labels) == 1:
        # A trailing dot makes a name absolute. "ai." is a public top-level
        # domain, so a single label with a dot is refused.
        return host == "localhost" or not absolute
    return last in ("localhost", "test", "internal", "local")


def _internal_ipv4(address: ipaddress.IPv4Address) -> bool:
    return any(address in network for network in _INTERNAL_V4)


def _internal_ipv6(text: str) -> bool:
    try:
        address = ipaddress.IPv6Address(text)
    except ValueError:
        return False
    if address == ipaddress.IPv6Address("::1"):
        return True
    if address in ipaddress.IPv6Network("fc00::/7"):
        return True
    mapped = address.ipv4_mapped
    return mapped is not None and _internal_ipv4(mapped)


def is_header_safe(key: str) -> bool:
    """False for a key with a control character, a space or a non-ASCII character.

    Such a key cannot go into an HTTP header. An HTTP library then puts the full
    header, with the key, into its error text.
    """
    return re.fullmatch(r"[\x21-\x7e]+", key) is not None


def key_problem(key: str) -> str | None:
    """Returns a warning about the form of the key, or None."""
    if not re.fullmatch(r"(?:mt|rb)[sp]_[0-9a-f]{32}", key):
        return (
            "The key does not have the form mts_ plus 32 hex characters. The server will refuse it."
        )
    if key.startswith(("mtp_", "rbp_")):
        return (
            "The key is a browser key (mtp_ or rbp_). "
            "A Python app must use the server key (mts_ or rbs_)."
        )
    return None

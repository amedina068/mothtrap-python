# Changelog

All notable changes to the `mothtrap` package are in this file. The format follows [Keep a Changelog](https://keepachangelog.com/en/1.1.0/). The package uses [Semantic Versioning](https://semver.org/).

## [Unreleased]

The first version of the Python SDK. It speaks protocol 1.2 and sends `event` items, so it works with Mothtrap server v0.4.0 and later. Python 3.10 to 3.14.

### Added

- `mothtrap.init()` with the option names of mothtrap-php: `url`, `key`, `environment`, `release`, `before_send`, `sample_rate`, `send_user_email` and more. The SDK reads `MOTHTRAP_URL`, `MOTHTRAP_KEY`, `MOTHTRAP_ENVIRONMENT` and `MOTHTRAP_RELEASE`, and the old `RUSTYBAR_*` names as a fallback.
- `capture_exception()`, `capture_message()`, `capture_event()`, `add_breadcrumb()`, `set_user()`, `set_tag()`, `set_tags()`, `set_context()`, `set_extra()`, `set_fingerprint()`, `set_transaction()`, `set_level()`, `flush()`, `close()` and `last_event_id()`.
- Scopes in a `contextvars.ContextVar`: each thread, asyncio task and request has its own user and breadcrumbs. `new_scope()`, `isolation_scope()` and `get_global_scope()`.
- A background thread that sends the events in batches, with a bounded queue. A full queue drops the new event and writes a debug log. At exit, the SDK sends the queued events for up to `shutdown_timeout` seconds.
- The transport obeys the protocol: the retries with full jitter, `Retry-After`, `Mothtrap-Rate-Limits` and `Rustybar-Rate-Limits`, the split on `413`, the turn-off for 10 minutes on `401`, `403`, `404` and `405`, and gzip for a body larger than 1 KiB. It never follows a redirect.
- `sys.excepthook` and `threading.excepthook` capture the uncaught exceptions. The option `register_error_handlers` turns them off.
- Frames with the qualified function name, the module, the relative file, the line and 5 source lines. `in_app` only with an explicit rule. Local variables only with `include_frame_vars`.
- Exception chains through `__cause__` and `__context__`, newest first. Each cause has `mechanism.data.relation`.
- A `logging` handler. A record becomes a breadcrumb from `logging_breadcrumb_level` and an event from `logging_event_level`.
- WSGI and ASGI middleware, a Django middleware and app config, and a Flask integration. FastAPI and Starlette use the ASGI middleware.
- The privacy defaults and the scrubber of mothtrap-php: only `user.id`, a header allow list, no cookies and no request body by default.
- `MemoryTransport` for the tests of an app.
- The contract driver `python-plain`. It passes 30 scenarios of the `mothtrap-protocol` tag `protocol-v1.2.0` against the reference server.

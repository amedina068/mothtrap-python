# mothtrap-python

Mothtrap is a self-hosted error tracker. This package is the Python SDK of [Mothtrap](https://mothtrap.amedina.me). It is on [PyPI](https://pypi.org/project/mothtrap/). It sends errors and log messages with the Mothtrap ingest protocol v1.

The package has no runtime dependencies. The Django, Flask, FastAPI, Starlette, Celery, WSGI and ASGI integrations import their framework only when your app uses them.

## Support

| SDK | Protocol | Oldest Mothtrap | Python |
|---|---|---|---|
| 0.4.x | 1.3 | v0.4.0 | 3.10, 3.11, 3.12, 3.13, 3.14 |
| 0.3.x | 1.3 | v0.4.0 | 3.10, 3.11, 3.12, 3.13, 3.14 |
| 0.2.x | 1.3 | v0.4.0 | 3.10, 3.11, 3.12, 3.13, 3.14 |

The SDK sends the header `Mothtrap-Protocol: 1.3`. It sends only `event` items, so a server of protocol 1.0, 1.1 or 1.2 accepts them. Such a server drops the exception tree fields of protocol 1.3 and reads the exceptions as a chain.

## Install

Install the package with pip or uv:

```sh
pip install mothtrap
uv add mothtrap
```

The extras `django`, `flask`, `fastapi`, `starlette` and `celery` install a supported version of the framework. The SDK does not need them.

## Quick start

1. Open the project in Mothtrap. Copy the server key (`mts_...`) from the Keys page.
2. Set the URL and the key in the environment:

   ```dotenv
   MOTHTRAP_URL=https://errors.example.com
   MOTHTRAP_KEY=mts_...
   ```

3. Start the SDK as early as possible, for example at the top of the entry point of your app:

   ```python
   import mothtrap

   mothtrap.init(environment="production")
   ```

`init()` installs `sys.excepthook` and `threading.excepthook`. Each hook captures the exception first, then it calls the hook that the app had before. The capture does not wait for the network, so the traceback is not late. The SDK sends the events from a background thread. At exit, it sends the queued events for up to 2 seconds. During an outage pause, it does not wait (see [When Mothtrap is down](#when-mothtrap-is-down)).

If a hook of your app ends the process with `os._exit()`, Python runs no exit handler. Call `mothtrap.flush()` in that hook first.

Python also runs no exit handler when a signal such as `SIGTERM` ends the process. The ASGI middleware sends the queued events when the server stops (see [FastAPI and Starlette](#fastapi-and-starlette)). In a script or a worker with no signal handler, send the events first and then end the process with the same signal:

```python
import os
import signal

import mothtrap


def stop(signum, frame):
    mothtrap.flush()
    signal.signal(signum, signal.SIG_DFL)
    signal.raise_signal(signum)
    # Linux ignores this signal in the first process of a container (PID 1).
    os._exit(128 + signum)


signal.signal(signal.SIGTERM, stop)
```

Do not call `sys.exit()` in the handler when the app uses a `multiprocessing.Pool`. The pool stops its workers with `SIGTERM`, and the `SystemExit` can stop a worker at any line.

CAUTION: Do not use this code in a module that a web server imports. It replaces the signal handler of the server.

## Send events

```python
import mothtrap

try:
    payments.charge(order)
except Exception as error:
    mothtrap.capture_exception(error)

mothtrap.capture_message("Order {order} failed", "warning", {"order": order.id})

mothtrap.add_breadcrumb("Cart loaded", "app", data={"items": 3})
mothtrap.set_user({"id": user.id})
mothtrap.set_tag("tenant", "acme")
mothtrap.set_context("order", {"id": order.id})

with mothtrap.new_scope() as scope:
    scope.set_fingerprint(["payments", "{{ default }}"])
    mothtrap.capture_message("The payment provider is slow", "warning")
```

A message with a placeholder, such as `{order}`, keeps its template. Mothtrap groups the events of one template in one issue.

| Function | Effect |
|---|---|
| `init(url=None, key=None, **options) -> Client` | Makes the global client. "Options" lists the options. |
| `capture_exception(error=None, *, level=None, mechanism=None) -> str \| None` | Sends an exception. With no argument, it sends the exception of the current `except` block. Returns the event id. A second capture of the same exception object does nothing, until a new request or `isolation_scope()` starts. |
| `capture_message(message, level="info", params=None) -> str \| None` | Sends a message. `params` is a dict for the placeholders, or a list. |
| `capture_event(event) -> str \| None` | Sends an event in the shape of the protocol. |
| `add_breadcrumb(message=None, category=None, *, type="default", level="info", data=None)` | Adds a breadcrumb to the current scope. |
| `set_user(user)`, `set_tag(key, value)`, `set_tags(tags)`, `set_context(name, context)`, `set_extra(key, value)`, `set_fingerprint(parts)`, `set_transaction(name)`, `set_level(level)` | Change the current scope. |
| `new_scope()` | A context manager with a copy of the current scope. The changes go away at the end of the block. |
| `isolation_scope()` | A context manager with a new scope for one request, job or task. It has no breadcrumbs and no user. |
| `get_current_scope()`, `get_global_scope()` | The current scope, and the scope of the whole process. |
| `flush(timeout=2.0) -> bool` | Sends the queued events now. Returns `False` when the time is over. |
| `close(timeout=None) -> bool` | Sends the queued events, then stops the global client. |
| `last_event_id() -> str \| None` | The id of the last event. |
| `get_client() -> Client \| None` | The global client. |

Each function does nothing before `init()`. A second `init()` replaces the client and does not wait: the old client sends its queued events in the background, with one try. Each function catches its own errors. The SDK never throws into the app.

The levels are `debug`, `info`, `warning`, `error`, `critical` and `fatal`. A function that takes a level also takes a `logging` number, for example `logging.ERROR`.

## Choose what to report

These options of `init()` choose the events. All of them are off by default.

| Option | Drops |
|---|---|
| `ignore_exceptions` | The exceptions of these classes and of their subclasses. An entry is a class or a class name, for example `"myapp.errors.Expected"`. One entry needs no list. |
| `ignore_messages` | The events with one of these texts in the message, also in the message of an exception. |
| `ignore_transactions` | The events of these transactions, for example `"GET /health"`. `*` is a wildcard. |
| `ignore_loggers` | The events and the breadcrumbs of these loggers and of their children. `*` is a wildcard. |
| `min_level` | The events below this level: `debug`, `info`, `warning`, `error` or `fatal`. It only removes events. `logging_event_level` decides first which log lines are events. |

A pattern can also be a compiled `re.Pattern`. The rules apply to each capture, also to `capture_exception()`. An ignored event costs almost nothing. For a rule of your own, use `before_send`. With `debug=True`, the SDK logs why an event did not go out. It writes no line for a log record that is only a breadcrumb: a record below `logging_event_level`, or each record when this option is not set.

```python
import logging
import re

import mothtrap

mothtrap.init(
    ignore_messages=["Broken pipe", re.compile(r"^Timeout after \d+ ms")],
    ignore_transactions=["GET /health", "* /internal/*"],
    ignore_loggers=["urllib3"],
    logging_event_level=logging.ERROR,
)
```

`before_send` gets the exception in `hint["exception"]` and the `logging.LogRecord` in `hint["log_record"]`:

```python
import mothtrap


def before_send(event, hint):
    record = hint.get("log_record")
    if record is not None and getattr(record, "expected", False):
        return None
    return event


mothtrap.init(before_send=before_send)
```

If the scrubber filters a key that is not a secret, give its name to `scrub_allow`. The name applies everywhere: in the request, `extra`, the tags and the other data. Do not give it the name of a credential.

```python
import mothtrap

mothtrap.init(scrub_allow=["session_type"], tags={"service": "billing"})
```

## Scopes, threads and asyncio

The scope holds the user, the tags, the contexts, the extra data, the fingerprint, the transaction and the breadcrumbs of the next events. The SDK keeps the scope in a `contextvars.ContextVar`:

- Each thread has its own scope. A user that one thread sets does not go into the events of another thread.
- Each asyncio task has its own scope. A task sees the data of its parent. A change in a task does not go into the parent or into the other tasks.
- The framework integrations give each request its own scope.

For a job in a worker, use `isolation_scope()`:

```python
import mothtrap


def run_job(job):
    with mothtrap.isolation_scope():
        mothtrap.set_context("job", {"name": job.name, "attempts": job.attempts})
        mothtrap.set_transaction(job.name)
        job.run()
```

A new thread starts with an empty scope. To give it the scope of the request, wrap the function with `bind_scope()`. It copies the scope at this moment, and each run changes its own copy only. It works with a plain function, not with `async def` or a generator. On Python 3.14, an exception that ends a thread has the scope of the thread only with `bind_scope()`:

```python
from concurrent.futures import ThreadPoolExecutor

import mothtrap

with ThreadPoolExecutor() as pool:
    pool.submit(mothtrap.bind_scope(send_mail), order.id)
```

The global scope applies to all events in all threads. Change it at startup, before the app starts its threads, with `mothtrap.get_global_scope()`. For tags, use the option `tags`.

An asyncio task that fails and that no code awaits makes one event, with `handled` false. It comes when Python removes the task. Another request can be active then, so the event has only the data of the global scope. To turn it off, use `asyncio_task_errors=False`. If your app has its own exception handler on the loop, Python calls only that handler. Then capture the exception there.

The id of `set_user()` can be a `str`, an `int`, a `uuid.UUID`, a `decimal.Decimal` or an `ObjectId`. The SDK does not read or send another object as the id, and logs one line. Give it `user.id`, not `user`.

## multiprocessing

A child process of `multiprocessing` or of a `ProcessPoolExecutor` sends its queued events before it ends, for up to `shutdown_timeout`. The SDK also captures the exception that ends a `Process`. Call `init()` when Python imports the main module, and not only under `if __name__ == "__main__"`. The start methods `spawn` and `forkserver` import the main module again in the child, and the child needs its own `init()`.

- An exception that a pool task raises goes to the parent. The SDK captures it only when your code calls `capture_exception()`. If the task and the parent both capture it, you get two events.
- `Pool.terminate()`, and the end of a `with Pool()` block, stop the workers with `SIGTERM`. The events of the last 5 seconds can be lost. Call `mothtrap.flush()` at the end of the task, use the signal handler of the [Quick start](#quick-start), or call `pool.close()` and `pool.join()` before the end of the block.
- On Python 3.12 and earlier, Python tells the SDK about the end of the child before the other threads of the child end. The SDK then sends their later events at once. An event of the last milliseconds of such a thread can be lost.
- After `os.fork()`, call `mothtrap.flush()` before `os._exit()`.

## Logging

`init()` reads the records of the `logging` module. By default, each record at `INFO` or higher becomes a breadcrumb. No record becomes an event, until you set a level:

```python
import logging
import mothtrap

mothtrap.init(logging_event_level=logging.ERROR)
```

- Without this option, an error that your code catches and logs with `logger.exception()` sends no event. It is only a breadcrumb. With this option, it sends an event with `handled` true.
- The values in `extra=` of the log call go into `extra` of the event.
- A record with `exc_info`, for example from `logger.exception()`, sends the exception. If the SDK already captured that exception object, the record sends nothing more. This also applies when your code raises the exception again and nothing handles it. The event then keeps `handled` true.
- A record with no exception has the frame of its log call. With `stack_info=True`, it has the full stack.
- The event keeps the `%s` template of the record and its arguments, so Mothtrap groups the events of one log call.
- The level of each logger of your app applies first. A record that its logger drops does not reach the SDK. A disabled logger sends nothing.
- To turn the integration off, set both `logging_breadcrumb_level` and `logging_event_level` to `None`.

The SDK does not change the log output of your app. It adds no handler to the root logger, because Python then ignores a later `logging.basicConfig()` and hides the warnings of an app with no logging setup. In place of a handler, the SDK wraps the function `logging.Logger.callHandlers`. The handlers of your app get each record first. `close()` puts back the function of Python.

The SDK does not see the records of a logger with `propagate = False`. For such a logger, or for other levels, add the handler of the SDK to the logger. A record that the SDK sees two times gives one event:

```python
import logging
from mothtrap.integrations.logging import MothtrapHandler

logging.basicConfig()
logging.getLogger("billing").addHandler(MothtrapHandler(event_level=logging.WARNING))
```

The SDK handler prints nothing. When no other handler gets the records of a logger, they do not appear on the console. In the example, `logging.basicConfig()` adds the console handler to the root logger. A logger with `propagate = False` needs its own console handler, for example `logging.StreamHandler()`.

## Django

Add the app and the middleware in `settings.py`. Put the middleware first:

```python
INSTALLED_APPS = [
    "mothtrap.integrations.django",
    # ...
]

MIDDLEWARE = [
    "mothtrap.integrations.django.MothtrapMiddleware",
    # ...
]

MOTHTRAP = {
    "environment": "production",
}
```

- The app config calls `mothtrap.init(**settings.MOTHTRAP)` when the SDK has no client. It listens to the signal `got_request_exception`.
- The middleware gives each request its own scope. The transaction is the route, for example `POST /orders/<int:order_id>/`.
- The user comes from `request.user` at capture time. The SDK starts no database query to find the user, because the database can be the cause of the error. Thus an event has a user only when your app read `request.user` before the error. The SDK sends only the id, unless the options allow the email and the user name.
- The SDK does not send the exceptions that Django turns into an answer `400`, `403` or `404`: `Http404`, `PermissionDenied`, `SuspiciousOperation`, `BadRequest` and `MultiPartParserError`. With `logging_event_level`, the SDK also does not send them from the loggers of Django, for example `django.security.DisallowedHost`. To send one, call `mothtrap.capture_exception(error)` in your view or in your error handler.
- The middleware is sync only. Django runs it in a thread for an async view.

## Flask

```python
from flask import Flask
import mothtrap
from mothtrap.integrations.flask import init_app

mothtrap.init(environment="production")
app = Flask(__name__)
init_app(app)
```

`init_app()` wraps `app.wsgi_app` with the WSGI middleware and listens to the signal `got_request_exception`. The transaction is the URL rule, for example `GET /orders/<int:order_id>`.

If your app has `@app.errorhandler(Exception)`, Flask sends no signal and the SDK does not see the error. Call `mothtrap.capture_exception(error)` in that handler.

## FastAPI and Starlette

```python
from fastapi import FastAPI
import mothtrap
from mothtrap.integrations.asgi import MothtrapASGIMiddleware

mothtrap.init(environment="production")
app = FastAPI()
# Add your other middleware here.
app.add_middleware(MothtrapASGIMiddleware)
```

Add the Mothtrap middleware last. Starlette puts the last middleware around the others, so the SDK also sees their errors. You can also wrap the app at the end of the module: `app = MothtrapASGIMiddleware(app)`.

- The middleware captures the exceptions that the app does not handle.
- It also captures an exception that an error handler answers with the status 500, for example `HTTPException(500)`. Its `handled` is `true`. An exception with another status, for example `HTTPException(404)`, is not an error, so the SDK does not send it. If the SDK already captured a cause of the exception in the same request, it sends nothing more.
- It does not capture the end of a connection (`ClientDisconnect`, `WebSocketDisconnect`) or a cancelled request.
- The transaction is the route template with the prefixes of its routers and mounts, for example `GET /api/orders/{order_id}`. If the prefix of a mount is not certain, the transaction has only the route template of the mounted app. This occurs when you mount one app two times, or when another middleware wraps the mounted app.
- When the server stops, the middleware sends the queued events for up to `shutdown_timeout`. It does this at the end of the ASGI lifespan, before the server ends the process. A server or an app with no lifespan, for example Django on uvicorn, can lose the events of the last 5 seconds at a `SIGTERM`.

A middleware with `@app.middleware("http")` or of the type `BaseHTTPMiddleware` hides the exception of an error handler from the Mothtrap middleware. If your app has one, `HTTPException(500)` sends no event. Then capture it in the handler, with the condition for the status:

```python
import mothtrap
from fastapi import FastAPI
from fastapi.exception_handlers import http_exception_handler
from starlette.exceptions import HTTPException

app = FastAPI()


@app.exception_handler(HTTPException)
async def on_http_exception(request, error):
    client = mothtrap.get_client()
    if error.status_code == 500 and client is not None:
        # When the SDK already sent the cause, for example from a log line, send nothing more.
        if not client.was_cause_captured(error):
            mothtrap.capture_exception(error)
    return await http_exception_handler(request, error)
```

## Celery

`init()` turns the integration on when your app imported Celery before. If `init()` runs first, add one line: `from mothtrap.integrations import celery; celery.setup()`.

The integration works with Celery 5.3 and later, and with the pools prefork, threads, solo and gevent.

- A failed task makes one event. The transaction is the task name, and the tag `celery_task_id` has its id. The SDK never sends the arguments of the task.
- `Retry`, `Ignore`, `Reject` and the exceptions in `throws` make no event. A task with retries makes one event, when no retry is left.
- Each task starts with a clean scope. It has the tags that your app set at the start of the worker, and the data that a receiver of `task_prerun` sets.
- Call `init()` also in the main process of the worker, for example in the module of the Celery app. Only the main process knows about a hard time limit and a lost child process. An `init()` in `worker_process_init` alone gives no event for them.
- If `on_failure()` of your task captures or logs a hard time limit, you get two events. Celery gives another exception object to each one. Remove your own capture.
- The events of a time limit and of a lost child process have the task name as their group. Celery tells about a killed child process 10 seconds later.
- A child process sends its events before it ends, also with `--max-tasks-per-child=1`. When Mothtrap is down, only the first child waits, for `shutdown_timeout` at most.
- A task that calls `sys.exit()` makes an event only in the pool prefork of Celery 5.7 and later. In the other cases, Celery sends no signal for it.

## Other WSGI and ASGI apps

```python
from mothtrap.integrations.wsgi import MothtrapWSGIMiddleware
from mothtrap.integrations.asgi import MothtrapASGIMiddleware

application = MothtrapWSGIMiddleware(application)  # WSGI
app = MothtrapASGIMiddleware(app)  # ASGI
```

Each request gets its own scope and its request data. The middleware captures the exception, then raises it again. The ASGI middleware does all that "FastAPI and Starlette" tells.

Before version 2.0.27, uWSGI runs no threads by default, and then the SDK sends no event before the process stops. Add `enable-threads = true` to its configuration. `init()` logs one line about it.

## Options

| Option | Default | Effect |
|---|---|---|
| `url` | `MOTHTRAP_URL` | The base URL of the Mothtrap server. It must start with `https://`. The SDK accepts `http://` only for an internal host (see [HTTPS and internal hosts](#https-and-internal-hosts)). A URL with a user name or a password is not valid. If the URL is not valid, the SDK logs one error and sends nothing. |
| `key` | `MOTHTRAP_KEY` | The server key of the project (`mts_...`). A key from before the rename starts with `rbs_` and stays valid. The `repr()` of the options does not show the key. If the key has a space, a control character or a non-ASCII character, the SDK logs one error and sends nothing. The key never goes into a log line. |
| `enabled` | `MOTHTRAP_ENABLED`, else `True` | `False` turns off all sends. Use it in tests. |
| `environment` | `MOTHTRAP_ENVIRONMENT`, else `production` | The environment of the events. |
| `release` | `MOTHTRAP_RELEASE`, else the commit of `.git/HEAD` | The release of the events. The SDK reads the git files and runs no command. |
| `dist` | `None` | The build of the release. |
| `server_name` | the host name | The `server_name` of the events. |
| `sample_rate` | `1.0` | The share of the events that the SDK sends, from 0 to 1. |
| `before_send` | `None` | `fn(event, hint) -> event or None`. Changes the event, or returns `None` to drop it. After a drop, a second capture of the same exception calls the function again, for example when a log line and a middleware both see the error. To send a random share of the events, use `sample_rate`. It decides one time for each exception. If the function raises, the SDK drops the event. |
| `before_breadcrumb` | `None` | `fn(breadcrumb, hint) -> breadcrumb or None`. Changes the breadcrumb, or returns `None` to drop it. If the function raises, the SDK drops the breadcrumb. |
| `ignore_exceptions`, `ignore_messages`, `ignore_transactions`, `ignore_loggers`, `min_level` | none | See [Choose what to report](#choose-what-to-report). |
| `tags` | `None` | A dict with the tags of all the events. A tag of the scope wins. |
| `max_breadcrumbs` | `50` | The number of breadcrumbs in an event (0 to 100). |
| `send_user_email` | `False` | Sends `user.email`. |
| `send_user_name` | `False` | Sends `user.username` and `user.name`, and custom fields such as `first_name`, `last_name`, `full_name` and `nickname`. |
| `send_user_ip` | `False` | Sends `user.ip_address` (the client address of a request) and the header `X-Forwarded-For`. |
| `send_exception_properties` | `False` | Sends all the fields of an exception, not only the small ones of "What the SDK sends". It never sends a request, a response, a config, a `doc`, a `content` or the arguments of a call. |
| `in_app_include`, `in_app_exclude` | `()` | Module prefixes such as `"myapp"`, or path prefixes. A frame that matches an entry gets `in_app`. An exclude entry wins. A frame that matches no entry has no `in_app`, and the server decides. |
| `project_root` | the current folder | Frame paths are relative to this folder. |
| `context_lines` | `5` | The source lines before and after each frame line (0 to 5). |
| `include_frame_vars` | `False` | Sends the local variables of each frame. |
| `attach_stacktrace` | `False` | Adds the call stack to a message event. |
| `request_body` | `"never"` | `"never"`, `"small"` (10 KiB or less) or `"always"` (64 KiB or less). The SDK sends only a JSON or form body. A file upload is never sent. |
| `request_headers` | `()` | More header names to send. The default allow list is `Accept`, `Accept-Language`, `Content-Type`, `Content-Length`, `Host`, `Origin`, `Referer`, `User-Agent`, `X-Request-Id` and `X-Forwarded-For`. The SDK sends `X-Forwarded-For` only when `send_user_ip` is `True` or when this option has the name. |
| `scrub` | `True` | Removes secrets before the send. The rules are the default PII rules of the server, plus the rules of "Privacy defaults". |
| `scrub_fields` | `()` | More key words to remove. |
| `scrub_allow` | `()` | Key names that the key rules do not filter. Upper case, `-` and `_` do not count. `scrub_fields` wins. The rules for the values still apply, for example for a card number. |
| `timeout` | `5.0` | The time limit of one full request in seconds, from the connect to the last byte of the answer. The maximum is 10. The request runs in the background thread. |
| `max_retries` | `3` | The retries of one batch. |
| `max_retry_wait` | `10.0` | The longest `Retry-After` that the SDK waits for before a retry. For a longer value, the SDK drops the batch and does not retry. |
| `compress` | `True` | Compresses a body larger than 1 KiB with gzip. |
| `max_queue_size` | `500` | The number of events that the SDK holds. It includes the events of the current request and of its retries. When the queue is full, the SDK drops the new event. |
| `max_queue_bytes` | `10485760` (10 MiB) | The size of the events that the SDK holds, as JSON. When the queue is full, the SDK drops the new event. |
| `outage_pause` | `60.0` | The length of an outage pause, in seconds. The minimum is 1. |
| `shutdown_timeout` | `2.0` | The longest wait at exit to send the queued events, in seconds. It is the total for the process, also after an uncaught exception. |
| `register_error_handlers` | `True` | Installs `sys.excepthook` and `threading.excepthook`, and connects Celery. |
| `logging_breadcrumb_level` | `logging.INFO` | The lowest level of a record that becomes a breadcrumb. `None` turns it off. |
| `logging_event_level` | `None` | The lowest level of a record that becomes an event. `None` turns it off. |
| `asyncio_task_errors` | `True` | Captures a failed asyncio task that no code awaits. It needs `register_error_handlers`. |
| `debug` | `MOTHTRAP_DEBUG`, else `False` | Logs the debug messages of the SDK to stderr, for example the cause for each event that does not go out. |
| `logger` | the `mothtrap` logger | `fn(message: str) -> None`. The SDK logs its own problems here, one time for each message. An outage pause and a rate limit have one line each time that they start. These lines never become events. |
| `transport` | the HTTP transport | An object with `send(items, sdk)`. `MemoryTransport` keeps the events for the tests of an app. |

An unknown option raises `TypeError`. A `request_body` value that is not valid raises `ValueError`. Both errors come from `init()` at startup, not from a capture.

Until version 1.0.0, the SDK reads an old `RUSTYBAR_*` name when the `MOTHTRAP_*` name is not set. It then logs one warning for each old name.

## HTTPS and internal hosts

The SDK sends the server key in each request. On plain HTTP, each network hop between the app and the server can read the key. Thus the SDK needs `https://` for a public host.

An app in Docker often reaches Mothtrap by an internal name, for example the Compose service `mothtrap`, with no TLS. The SDK accepts `http://` for these internal hosts:

| Host | Example |
|---|---|
| `localhost` | `http://localhost:8000` |
| A name with no dot, for example a Docker Compose service name | `http://mothtrap:8000` |
| A name that ends in `.localhost`, `.test`, `.internal` or `.local` | `http://mothtrap.internal`, `http://host.docker.internal` |
| A loopback or private IPv4 address: `127.0.0.0/8`, `10.0.0.0/8`, `172.16.0.0/12`, `192.168.0.0/16` | `http://172.18.0.5:8000` |
| The IPv6 loopback `::1`, or a unique local IPv6 address (`fc00::/7`) | `http://[fd00::5]:8000` |

The SDK refuses `http://` for all other hosts:

- Public names and public IP addresses.
- Link-local addresses (`169.254.0.0/16` and `fe80::/10`). Cloud metadata services use these addresses.
- An IPv4 address in a form other than four decimal numbers, for example `0x7f000001`, `2130706433` or `127.1`.
- A name with no dot plus a trailing dot, for example `mothtrap.`. The trailing dot makes it a public top-level domain.

The SDK reads the host from the URL text only. It does no DNS lookup. If a name with no dot resolves to a public address in your network, use `https://`.

The SDK never follows a redirect, so the key never goes to another host.

## Privacy defaults

The SDK sends little personal data by default:

- The email, the name and the IP address of the user need an option. This also applies to a custom field such as `first_name` or `last_login_ip`, and to the names `email`, `name`, `username`, `ip` and `ip_address` in a `user.data` that your code wrote. A phone number, an address and a birth date become `[Filtered]`, unless `scrub_allow` has the key. Another custom field, for example `plan`, goes out in `user.data`.
- `request.headers` has only the allow list. `Authorization`, `Cookie`, `Set-Cookie` and `Proxy-Authorization` are never sent unless you add them by name.
- No request body, no cookies, no environment variables and no local variables.
- The scrubber puts `[Filtered]` in place of the value of each sensitive key (`password`, `token`, `secret`, `session`, `cookie` and more) and of each card number. A number that starts with 0, 1 or 20 is not a card number, because times and dates start so.

The scrubber has the same rules as mothtrap-php, in addition to the default PII rules of the server:

- More key words. A key that contains `signature`, `jwt`, `bearer`, `sessid`, `dsn`, `credential`, `cvc`, `passcode` or `access_code` is sensitive. `sig`, `otp`, `pin` and `sid` must be a whole part of the key, for example `otp_code`. `pass` must be the last word. `code` and `key` must be the whole key or its last part, for example `user[code]`. So `status_code` and `cache_key_count` stay. The file [`tests/keys.json`](https://github.com/amedina068/mothtrap-python/blob/main/tests/keys.json) has more examples.
- Usual keys stay, for example `author`, `token_count`, `session_minutes`, `error.code` and `sort[key]`.
- Value patterns for free text. These values become `[Filtered]`: an email address, a `Bearer` token, a JSON Web Token, a Mothtrap key (`mts_`, `mtp_`, `rbs_` or `rbp_`), a bcrypt or Argon2 hash, the password in `scheme://user:password@host`, and the value of `key=value`, `"key": "value"` or `password: value1` with a sensitive key. The last form needs a value of 6 or more characters with a letter and a digit, because it is often prose. The headers `Authorization`, `Cookie`, `Set-Cookie` and `X-Api-Key` need a digit or 16 characters. A text that is JSON gets the rules for the keys and for the values.
- The API keys of common services: Stripe (`sk_live_`, `rk_live_`, `whsec_` and the test keys), OpenAI and Anthropic (`sk-`), GitHub (`ghp_`, `github_pat_` and more), AWS (`AKIA`, `ASIA`), Slack (`xoxb-` and more), Google (`AIza`) and GitLab (`glpat-`). Only this SDK has this rule. A secret with no known form stays in the text. Remove it in `before_send`.
- The free text is the exception messages, `message.formatted`, `message.params`, the breadcrumb messages, the tag values, the transaction, a request body that is a string, the query values and the source lines of the frames. It is also each text in `extra`, the contexts, the data of the user and of the breadcrumbs, and the local variables.
- A placeholder with a sensitive name, for example `{password}`, gets `[Filtered]` in place of its value.
- The `Referer` and `Origin` headers, the request URL and the URL of a breadcrumb get the URL rules. A part of the URL path becomes `[Filtered]` when it looks like a token: 32 or more letters, digits, `-` and `_`, with a digit, and not a UUID. A shorter token in the path stays. If your routes have short tokens in the path, remove them in `before_send`.

## What the SDK sends

- Frames are newest first. A frame has the function that holds its line, the module, the file relative to the project root, the absolute path and the line. An in-app frame also has 5 source lines before and after its line.
- The function is the qualified name, for example `Cart.total`. Python 3.11 and later give it. On Python 3.10, the SDK adds the class of `self` or `cls`.
- A frame has `in_app` only when it matches an entry of `in_app_include` or `in_app_exclude`. A frame that matches an exclude entry gets `in_app` false, also when it matches an include entry. A frame that matches an include entry gets `in_app` true. A frame that matches no entry has no `in_app`. The server applies its own rule to it, so the fingerprints of the server stay the same.
- The SDK reads the source lines only for an in-app frame. When a frame matches no entry, the SDK decides locally: a frame in `site-packages`, `dist-packages` or the standard library is not in-app. The SDK does not send this local decision as `in_app`.
- The SDK sends the linked exceptions with the rules of protocol 1.3. It walks the tree depth first: an exception, then each member of its group in order, then its cause. It follows `__cause__` first, then `__context__` unless `__suppress_context__` is true. The list has at most 10 exceptions, and each exception goes in one time only.
- With more than one exception, the first exception has `mechanism.exception_id` 0. Each other exception has `mechanism.type` `chained`, `exception_id` (its position in the list), `parent_id` and `source`. `source` is `__cause__`, `__context__` or `exceptions[<index>]` for a member of a group. With one exception, the SDK sends none of these fields.
- The context `exception` has the small fields of the exception: `code`, `errno`, `syscall`, `status`, `statusCode`, `status_code`, `sqlstate` and `pgcode`. The notes of `add_note()` are in `extra.notes`. The SDK runs no code of your class to read them.
- An `ExceptionGroup` or a `BaseExceptionGroup` gets `mechanism.is_exception_group` true, also with no member. Python 3.10 has no exception groups. There, the SDK knows the groups of the package `exceptiongroup`, which anyio uses.
- The serializer stops at depth 5, at 1,024 characters for each string and at 100 keys for each dict or list. An event is at most 1 MiB. The SDK first removes the data that it found itself, for example the fields and the notes of the exception. Then it removes the local variables, the request body, the old breadcrumbs, `extra` and the source lines, in this order, until the event fits.
- If `before_send`, `before_breadcrumb` or an event processor raises, the SDK drops the data, because the function can be the one that removes private data. The SDK logs one line with the type of the exception, and not its text.
- A breadcrumb keeps a serialized copy of its data, not the live objects.
- An object of Django in the event data starts no database query. A `QuerySet` becomes `[QuerySet of shop.models.Order]`. A model becomes its class and its primary key, for example `[shop.models.Order 7]`. The key is there only when its type is `int` or `uuid.UUID`, because a text key can be a secret. A lazy object that the app did not load becomes the name of its type. The SDK cannot stop a query in your own code: the `repr()` of your class, a `%s` in a log message, a placeholder in `capture_message()`, `set_tag()` or the `str()` of an exception.
- A capture inside `before_send`, an event processor or the logging handler is dropped. So the capture does not recurse. The SDK also drops a capture from a `__del__` method or a signal handler that interrupts the SDK, or that runs on the background thread of the SDK.

## Sending and retries

The SDK sends the events from one background thread. It sends a batch at 50 events, at 1 MiB of JSON, 5 seconds after the first event, or at `flush()`.

| Answer | What the SDK does |
|---|---|
| `202`, `422` | Done. The SDK never sends a rejected item again. |
| A network error, a timeout, `408`, `500`, `502`, `503`, `504` | Retries 3 times with a random wait of up to 1, 2 and 4 seconds, or with the wait of `Retry-After`. If no retry works, an outage pause starts. |
| Another `5xx`, for example `522` from a proxy | An outage pause starts, with no retry. |
| A `2xx` that is not from Mothtrap, for example an HTML page, or a redirect | An outage pause starts, with no retry. |
| `429` | Waits for `Retry-After` when it is 10 seconds or less, then retries. For a longer wait, the SDK drops the batch. Until the time is over, the SDK drops new events. It logs one line with the length of the wait. |
| `Mothtrap-Rate-Limits` (or the old `Rustybar-Rate-Limits`) | Blocks the item types of the header for the time of the header. If the block includes events, the SDK logs one line. |
| `413` | Splits the batch in two halves one time. |
| `400`, `415` | Drops the batch and logs one error. |
| `401`, `403`, `404`, `405` with a Mothtrap error code | Turns off the client for 10 minutes and logs one error. |
| `401`, `403`, `404`, `405` with no Mothtrap error code | An outage pause starts, with no retry. The answer can come from a proxy. |

The requests and the waits of one batch take at most 15 seconds. After that, the SDK drops the batch. The SDK reads at most 64 KiB of the body of an answer. An answer with a larger body is not from Mothtrap. When an answer has no Mothtrap error code, the SDK uses at most 1 hour of its `Retry-After`.

After `os.fork()`, the SDK starts a new background thread in the child process on the first capture. The child does not send the queued events of the parent.

The SDK works with gevent, also when gevent replaces the threads after `init()`. gunicorn does this with `--preload -k gevent`. The background thread is then a greenlet.

## When Mothtrap is down

Your app does not wait for Mothtrap. All the requests run in the background thread.

1. When a send fails and no retry remains, an outage pause of 60 seconds starts. The option `outage_pause` sets this time. If the server asks for a longer wait, the longer wait applies.
2. The SDK drops the events that wait in the queue. It never sends them after the pause.
3. During the pause, the SDK drops each new event before it builds the event. It opens no connection.
4. After the pause, the next send is one request with no retry. If this request fails, a new pause starts. If it works, normal operation starts again.

The SDK logs one line when a pause starts, for example:

```text
[mothtrap] The send to errors.example.com failed. The cause is the answer 503 cannot_store. The SDK drops all events for 60 seconds.
```

At exit, the process waits for `shutdown_timeout` (2 seconds) at most, one time. During a pause, it does not wait. If events are left, the SDK logs one line with their number and the cause:

```text
[mothtrap] The SDK stopped before it sent 3 events to errors.example.com. The cause is a timeout. The SDK does not send them later.
```

The number includes the events that the SDK dropped since the last batch that Mothtrap took. A process that ends with `os._exit()` or a signal writes no line, except when the ASGI middleware saw the stop of the server.

These parts of the SDK run in the thread of your app:

- The build of an event. The SDK reads the stack and the source lines, serializes the values and removes the secrets.
- The text of your objects: `repr()`, and `str()` for a dict key that is not a string. All the `repr()` calls of one event, and the reads of a mapping that is not a `dict`, share 0.1 seconds. After that, each other object becomes `[Truncated]`. If the name of a dict key is not known, the SDK does not send its value. The SDK cannot stop one slow `repr()` call.
- Your `before_send` and `before_breadcrumb` functions.

## Test your app

Use `MemoryTransport` to check the events in the tests of your app:

```python
import mothtrap


def test_checkout_reports_the_error():
    memory = mothtrap.MemoryTransport()
    mothtrap.init(transport=memory, register_error_handlers=False)
    checkout()
    mothtrap.flush()
    assert memory.events[0]["exceptions"][0]["type"] == "CardDeclined"
```

To turn the SDK off in tests, use `mothtrap.init(enabled=False)`.

## Troubleshooting

The SDK logs one line for each problem, with the prefix `[mothtrap]`, to the Python logger `mothtrap`. Set `debug=True` to also see the debug messages.

| Error code or message | Cause | Fix |
|---|---|---|
| `missing_key`, `malformed_key` | No key, or not the key form. | Set `MOTHTRAP_KEY` to the server key. It starts with `mts_`, or with `rbs_` for a key from before the rename. |
| `invalid_key` | The key is unknown or rotated. | Copy the current server key from the Keys page. |
| `key_disabled` | The key is off. | Turn the key on, or use another key. |
| `server_key_in_browser` | The request had an `Origin` header. | A Python app does not send `Origin`. Look for a proxy that adds it. |
| `unknown_version`, or a `404` that is not from Mothtrap | The server is older than v0.4.0, or the URL is wrong. | Upgrade Mothtrap, or correct `MOTHTRAP_URL`. |
| `rate_limited` | The key is over its limit. | Raise the limit of the key, or lower `sample_rate`. |
| "The SDK has no URL or no key" | `MOTHTRAP_URL` or `MOTHTRAP_KEY` is not set. | Set both, or give `url` and `key` to `init()`. |
| "The URL must start with https://" | `MOTHTRAP_URL` uses `http://` for a host that is not internal. | Use `https://`, or an internal host name (see [HTTPS and internal hosts](#https-and-internal-hosts)). |
| "The key has a space, a control character or a non-ASCII character" | A copy added a character inside the key, for example a line break. | Copy the server key again. |
| "The server ... limits the events" | The key is over its limit, or the server sent `Mothtrap-Rate-Limits`. | Raise the limit of the key, or lower `sample_rate`. |
| "The SDK stopped before it sent ..." | The process ended while Mothtrap did not answer, or during a pause. | Read the cause in the line. If the server is only slow, raise `shutdown_timeout`. |
| "The key is a browser key" | The key starts with `mtp_` or `rbp_`. | Use the server key (`mts_`). |
| "The queue of the SDK is full" (debug) | The app captures events faster than the server accepts them. | Lower `sample_rate`, or raise `max_queue_size` or `max_queue_bytes`. |
| "The send to ... failed" | Mothtrap or the network is down, or a proxy answers in place of Mothtrap. An outage pause started. | Read the cause in the line. Look at the server and at `MOTHTRAP_URL`. The SDK tries again after the pause. |
| A Django event has no user | The app did not read `request.user` before the error. | Read `request.user.pk` in a middleware, or call `mothtrap.set_user()`. |
| No event for `logger.exception()` | `logging_event_level` is not set. | Use `mothtrap.init(logging_event_level=logging.ERROR)`, or call `mothtrap.capture_exception()`. |
| An event is missing | An option, the sample rate, a limit or an outage pause dropped it, or the log record is only a breadcrumb. | Set `debug=True`, or `MOTHTRAP_DEBUG=1`, and read the cause. |
| No event for a failed Celery task | `init()` ran before the import of Celery, or only in the child processes. | See [Celery](#celery). |
| No breadcrumbs from `logging.info()` | The level of the logger of the app is `WARNING`, the default of the root logger. | Set the level of the logger to `INFO`, for example with `logging.basicConfig(level=logging.INFO)`. |
| No event for an uncaught exception | Another library replaced `sys.excepthook` after `init()`. | Call `init()` after that library, or capture the exception in your code. |

## Development

You need Python 3.10 or later, [uv](https://docs.astral.sh/uv/), Node 22.12 or later, and git.

```sh
git clone https://github.com/amedina068/mothtrap-python.git
cd mothtrap-python
uv sync
scripts/fetch-protocol.sh
```

`scripts/fetch-protocol.sh` clones the [mothtrap-protocol](https://github.com/amedina068/mothtrap-protocol) tag of `.protocol-ref` into `.mothtrap-protocol/`. The tests validate the batches against its JSON Schema. The contract suite uses its reference server.

| Check | Command |
|---|---|
| Tests with coverage | `uv run pytest --cov` |
| Format | `uv run ruff format --check .` |
| Lint | `uv run ruff check .` |
| Types (mypy strict) | `uv run mypy` |
| Version and CHANGELOG | `uv run python scripts/check_version.py` |
| Build and check the packages | `uv build && uv run twine check --strict dist/*` |
| Contract suite | `node .mothtrap-protocol/contract/runner/run.mjs --root .` |

The contract suite runs the `python-plain` driver of `contract/drivers/` against the scenarios of the pinned protocol tag. [CONTRIBUTING.md](CONTRIBUTING.md) gives the rules for a change. [`docs/RELEASING.md`](docs/RELEASING.md) describes the release to PyPI.

## License

MIT. See [LICENSE](LICENSE).

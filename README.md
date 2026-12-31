# mothtrap-python

The Python SDK of [Mothtrap](https://mothtrap.amedina.me), a self-hosted error tracker. It sends the errors and the log messages of a Python app to your Mothtrap server.

[PyPI](https://pypi.org/project/mothtrap/) · [Mothtrap server](https://github.com/amedina068/mothtrap) · [Website](https://mothtrap.amedina.me) · [CLI](https://github.com/amedina068/mothtrap-cli) · [Protocol](https://github.com/amedina068/mothtrap-protocol) · Other SDKs: [PHP](https://github.com/amedina068/mothtrap-php), [Laravel](https://github.com/amedina068/mothtrap-laravel), [JavaScript](https://github.com/amedina068/mothtrap-js), [Rust](https://github.com/amedina068/mothtrap-rust), [Go](https://github.com/amedina068/mothtrap-go)

## Install

Use pip or uv:

```sh
pip install mothtrap
uv add mothtrap
```

The package has no dependencies. The extras `django`, `flask`, `fastapi`, `starlette`, `celery` and `rq` install a supported version of the framework.

## Quick start

1. In Mothtrap, open the **Keys** page of the project and copy the server key (`mts_...`). Mothtrap shows a server key one time. If you do not have the key, click **Rotate** to get a new one. The old key then stops.
2. Set the URL and the key in the environment of the app:

   ```sh
   export MOTHTRAP_URL=https://errors.example.com
   export MOTHTRAP_KEY=mts_...
   ```

3. Start the SDK as early as possible, at the top of the entry point of your app:

   ```python
   import mothtrap

   mothtrap.init(environment="production")
   ```

The SDK does not load a `.env` file. You can also give `url` and `key` to `init()`.

The SDK now sends the exceptions that nothing catches, also in threads and in asyncio tasks. For a web framework, also do the steps of [Frameworks](#frameworks).

CAUTION: The server key is a secret. Keep it out of git and out of the front end.

## Make sure that it works

```sh
MOTHTRAP_DEBUG=1 python -c 'import mothtrap; mothtrap.init(); mothtrap.capture_message("Mothtrap works"); mothtrap.flush()'
```

The message is in the issues of the project after some seconds. If it is not there, read the lines with `[mothtrap]` and [Troubleshooting](#troubleshooting). A new key works after about 10 seconds.

## Frameworks

### Django

Add the app and the middleware in `settings.py`. Put the middleware first. You do not call `init()`:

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

`MOTHTRAP` takes each option of `init()`. The SDK does not send `Http404`, `PermissionDenied` and the other exceptions that Django answers with `400`, `403` or `404`.

### Flask

```python
from flask import Flask
import mothtrap
from mothtrap.integrations.flask import init_app

mothtrap.init(environment="production")
app = Flask(__name__)
init_app(app)
```

If your app has `@app.errorhandler(Exception)`, the SDK does not see the error. Call `mothtrap.capture_exception(error)` in that handler.

### FastAPI and Starlette

```python
from fastapi import FastAPI
import mothtrap
from mothtrap.integrations.asgi import MothtrapASGIMiddleware

mothtrap.init(environment="production")
app = FastAPI()
# Add your other middleware here.
app.add_middleware(MothtrapASGIMiddleware)
```

Add the Mothtrap middleware last, so that it also sees the errors of the other middleware. It sends an `HTTPException` only when the status is 500.

If your app has `@app.middleware("http")` or a `BaseHTTPMiddleware`, `HTTPException(500)` sends no event. Then capture it in the handler:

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

### Celery

Import Celery before you call `init()`. If you cannot, add `from mothtrap.integrations import celery; celery.setup()` after `init()`.

Call `init()` in the module of the Celery app, so that it also runs in the main process of the worker. Only the main process knows about a hard time limit and a lost child process. The SDK never sends the arguments of a task.

### RQ

Call `init()` in a settings module, and start the worker with `rq worker -c your_settings`. If you have your own worker script, call `init()` there after `import rq`. The SDK never sends the arguments of a job.

### Other WSGI and ASGI apps

```python
from mothtrap.integrations.wsgi import MothtrapWSGIMiddleware
from mothtrap.integrations.asgi import MothtrapASGIMiddleware

application = MothtrapWSGIMiddleware(application)  # WSGI
app = MothtrapASGIMiddleware(app)  # ASGI
```

With uWSGI before 2.0.27, add `enable-threads = true` to its configuration. Without it, the SDK sends no event before the process stops.

[Integrations](https://github.com/amedina068/mothtrap-python/blob/main/docs/integrations.md) has the details of each framework, and the rules for `multiprocessing`.

## Identify the user

Call `set_user()` in each request, after your authentication.

Django, in a middleware after `AuthenticationMiddleware`. The first read of `request.user` starts a database query:

```python
import mothtrap


def identify_user(get_response):
    def middleware(request):
        user = request.user
        if user.is_authenticated:
            mothtrap.set_user({"id": user.pk, "username": user.get_username()})
        return get_response(request)

    return middleware
```

Flask, after `init_app(app)`. Here, your app keeps its user in `g.user`:

```python
from flask import Flask, g
import mothtrap

app = Flask(__name__)


@app.before_request
def identify_user():
    user = g.get("user")
    if user is not None:
        mothtrap.set_user({"id": user.id, "username": user.username})
```

FastAPI, in a dependency:

```python
from fastapi import Depends, FastAPI
import mothtrap


async def identify_user():
    user = await load_user()  # Your authentication.
    mothtrap.set_user({"id": user.id, "username": user.username})


app = FastAPI(dependencies=[Depends(identify_user)])
```

In a Celery task or an RQ job, call `mothtrap.set_user()` at the start of the function. In a worker, a task never has the user of the request that queued it.

Your code decides. Each field that you give goes out: `id`, `email`, `username`, `name`, `ip_address` and your own fields, for example `plan` or `phone`. Your own fields go into `user.data`. No option is necessary.

- Passwords, tokens, card numbers and other credentials become `[Filtered]`, also in nested fields.
- If you give an object that is not a dict, for example a Django model, only its `id` goes out. Give a dict with the fields that you choose.
- `set_user(None)` removes the user. The event keeps the IP address of the request.

CAUTION: Do not give a full row of a database as a dict. `.values()` and `model_to_dict()` of Django, `vars(user)` and a row mapping of SQLAlchemy have each column, and each column goes out. The SDK cannot know that a column with the name `pw_digest` is a secret. Select the fields:

```python
import mothtrap

row = {"id": 7, "username": "ana", "pw_digest": "..."}  # A row of your database.

# Not safe: each column of the row goes out.
mothtrap.set_user(dict(row))

# Safe: only these two fields go out.
mothtrap.set_user({"id": row["id"], "username": row["username"]})
```

If your code gives no user, the SDK looks for the user of Django or of Flask-Login, and it starts no database query. It then sends only the `id`. The options `send_user_email` and `send_user_name` add the other fields. They do not change a user that you give. If the `id` that the SDK finds is an email address, it goes out only with `send_user_email`. If it is a secret, it does not go out.

### The IP address behind a proxy

If a proxy or a load balancer is in front of your app, the address of the connection is the address of the proxy. The SDK does not read `X-Forwarded-For`, because any client can write it. Tell your server which proxy it can trust:

- Flask and other WSGI apps: `app.wsgi_app = ProxyFix(app.wsgi_app, x_for=1)`, from `werkzeug.middleware.proxy_fix`.
- FastAPI and Starlette: `uvicorn app:app --proxy-headers --forwarded-allow-ips=10.0.0.1`, with the address of your proxy.
- Django: a middleware that sets `request.META["REMOTE_ADDR"]` from the header of your proxy.

An `ip_address` that you give to `set_user()` wins.

## Send events

```python
import mothtrap

try:
    payments.charge(order)
except Exception as error:
    mothtrap.capture_exception(error)

# Mothtrap groups the events of one template in one issue.
mothtrap.capture_message("Order {order} failed", "warning", {"order": order.id})

mothtrap.add_breadcrumb("Cart loaded", "app", data={"items": 3})
mothtrap.set_user({"id": user.id})
mothtrap.set_tag("tenant", "acme")
mothtrap.set_context("order", {"id": order.id})

# These changes apply only to the events in the block.
with mothtrap.new_scope() as scope:
    scope.set_fingerprint(["payments", "{{ default }}"])
    mothtrap.capture_message("The payment provider is slow", "warning")
```

| Function | Effect |
|---|---|
| `init(url=None, key=None, **options)` | Makes the global client. A second call replaces it. |
| `capture_exception(error=None, *, level=None, mechanism=None)` | Sends an exception, by default the one of the current `except` block. Returns the event id. |
| `capture_message(message, level="info", params=None)` | Sends a message. |
| `capture_event(event)` | Sends an event in the shape of the protocol. |
| `add_breadcrumb(message=None, category=None, *, type="default", level="info", data=None)` | Adds a breadcrumb. |
| `set_user()`, `set_tag()`, `set_tags()`, `set_context()`, `set_extra()`, `set_fingerprint()`, `set_transaction()`, `set_level()` | Change the current scope. |
| `new_scope()` | A `with` block with a copy of the current scope. |
| `isolation_scope()` | A `with` block with a clean scope, for one job. |
| `bind_scope(function)` | Gives the current scope to a function that runs in another thread. |
| `get_current_scope()`, `get_global_scope()` | The current scope, and the scope of the whole process. |
| `flush(timeout=2.0)` | Sends the queued events now. Returns `False` when the time is over. |
| `close(timeout=None)` | Sends the queued events, then stops the client. |
| `last_event_id()`, `get_client()` | The id of the last event, and the global client. |

The functions do nothing before `init()`, and they never throw into the app. The levels are `debug`, `info`, `warning`, `error`, `critical` and `fatal`, or a number of `logging`.

### Logging

By default, the log records at `INFO` or higher become breadcrumbs. To send the errors that your code logs, for example with `logger.exception()`, set `logging_event_level`:

```python
import logging
import mothtrap

mothtrap.init(logging_event_level=logging.ERROR)
```

The SDK does not see the records of a logger with `propagate = False`. For such a logger, or for another level, add the handler of the SDK. This handler prints nothing, so keep a console handler:

```python
import logging
from mothtrap.integrations.logging import MothtrapHandler

logging.basicConfig()
logging.getLogger("billing").addHandler(MothtrapHandler(event_level=logging.WARNING))
```

### Jobs and threads

Each thread, each asyncio task and each web request has its own scope. For a job in a worker, use `isolation_scope()`:

```python
import mothtrap


def run_job(job):
    with mothtrap.isolation_scope():
        mothtrap.set_context("job", {"name": job.name, "attempts": job.attempts})
        mothtrap.set_transaction(job.name)
        job.run()
```

A task that still runs after the end of its request has no URL, no route and no IP address in its events. The user, the tags and the breadcrumbs of your code stay. For a queue worker, use `isolation_scope()`.

A new thread starts with an empty scope. To give it the scope of the request, use `bind_scope()`:

```python
from concurrent.futures import ThreadPoolExecutor

import mothtrap

with ThreadPoolExecutor() as pool:
    pool.submit(mothtrap.bind_scope(send_mail), order.id)
```

`bind_scope()` does not work with `async def` or a generator.

### Signals

Python runs no exit handler when a signal such as `SIGTERM` ends the process. In a script or a worker with no signal handler, send the events first:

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

CAUTION: Do not use this code in a module that a web server imports. It replaces the signal handler of the server.

### Tests of your app

To send nothing in the tests, set `MOTHTRAP_ENABLED=false`. To read the events, use `MemoryTransport`:

```python
import mothtrap


def test_checkout_reports_the_error():
    memory = mothtrap.MemoryTransport()
    mothtrap.init(transport=memory, register_error_handlers=False)
    checkout()
    mothtrap.flush()
    assert memory.events[0]["exceptions"][0]["type"] == "CardDeclined"
```

## Options

Give the options to `init()`. An unknown option raises `TypeError`.

| Option | Default | Effect |
|---|---|---|
| `url` | `MOTHTRAP_URL` | The base URL of the Mothtrap server. See [HTTPS and internal hosts](#https-and-internal-hosts). |
| `key` | `MOTHTRAP_KEY` | The server key of the project. |
| `enabled` | `MOTHTRAP_ENABLED`, else `True` | `False` turns off all sends. |
| `environment` | `MOTHTRAP_ENVIRONMENT`, else `production` | The environment of the events. |
| `release` | `MOTHTRAP_RELEASE`, else the commit of `.git/HEAD` | The release of the events. |
| `dist` | `None` | The build of the release. |
| `server_name` | the host name | The server name in the events. |
| `tags` | `{}` | Tags for all events, for example `{"region": "mx"}`. |
| `debug` | `MOTHTRAP_DEBUG`, else `False` | Logs the cause for each event that does not go out. |
| `min_level` | `None` | The lowest level that goes out: `debug`, `info`, `warning`, `error`, `critical` or `fatal`. |
| `ignore_exceptions` | `()` | Classes, or class names such as `"myapp.errors.Expected"`. The subclasses count too. |
| `ignore_messages` | `()` | Parts of the message. |
| `ignore_transactions` | `()` | Transaction names, for example `"GET /health"`. `*` matches each text. |
| `ignore_loggers` | `()` | Logger names. Their children count too. `*` matches each text. |
| `sample_rate` | `1.0` | The share of the events that go out, from 0 to 1. |
| `before_send` | `None` | `fn(event, hint)`. Returns the event, or `None` to drop it. If it raises, the SDK drops the event. |
| `before_breadcrumb` | `None` | `fn(breadcrumb, hint)`. Returns the breadcrumb, or `None` to drop it. |
| `max_breadcrumbs` | `50` | The breadcrumbs that an event keeps, from 0 to 100. |
| `send_user_email` | `False` | Adds the `email` of the user that the SDK finds. |
| `send_user_name` | `False` | Adds the `username` and the `name` of the user that the SDK finds. |
| `send_user_ip` | `True` | Adds the [IP address](#the-ip-address-behind-a-proxy) of the client to the user. `False` sends no address. |
| `send_exception_properties` | `False` | Sends all the fields of an exception, but no request, response or config. |
| `request_body` | `never` | `never`, `small` (10 KiB or less) or `always` (64 KiB or less). The SDK sends only JSON and forms, and never a file. |
| `request_headers` | `()` | More request headers to send. |
| `include_frame_vars` | `False` | Sends the local variables of each frame. They can have personal data. |
| `scrub` | `True` | Replaces secrets with `[Filtered]` before the send. |
| `scrub_fields` | `()` | More key names to filter. |
| `scrub_allow` | `()` | Exact key names that the scrubber keeps, for example `session_type`. |
| `attach_stacktrace` | `False` | Adds the call stack to a message. |
| `context_lines` | `5` | The source lines before and after each frame line, from 0 to 5. |
| `in_app_include` | `()` | Module or path prefixes of the frames that are in your app. |
| `in_app_exclude` | `()` | Module or path prefixes of the frames that are not in your app. |
| `project_root` | the current folder | Frame paths are relative to this folder. |
| `register_error_handlers` | `True` | Installs `sys.excepthook` and `threading.excepthook`, and connects Celery and RQ. |
| `asyncio_task_errors` | `True` | Sends the error of an asyncio task that no code awaits. |
| `logging_breadcrumb_level` | `logging.INFO` | The lowest level of a log record that becomes a breadcrumb. `None` turns it off. |
| `logging_event_level` | `None` | The lowest level of a log record that becomes an event. `None` turns it off. |
| `shutdown_timeout` | `2.0` | The longest wait at exit to send the queued events, in seconds. |
| `timeout` | `5.0` | The time limit of one request, in seconds. The maximum is 10. |
| `max_retries` | `3` | The retries of one batch. |
| `max_retry_wait` | `10.0` | The longest `Retry-After` before a retry, in seconds. For a longer time, the SDK drops the batch. |
| `outage_pause` | `60.0` | The length of the outage pause, in seconds. The minimum is 1. |
| `max_queue_size` | `500` | The events that the queue keeps. A full queue drops the new events. |
| `max_queue_bytes` | `10485760` | The bytes of JSON that the queue keeps. |
| `compress` | `True` | Compresses a body larger than 1 KiB with gzip. |
| `logger` | the logger `mothtrap` | `fn(message: str)`. Gets the log lines of the SDK. |
| `transport` | the HTTP transport | An object with `send(items, sdk)`, for example `MemoryTransport`. |
| `sdk_name` | the name of this SDK | Only for packages that use this SDK. |
| `integrations` | `()` | Only for packages that use this SDK. |

### HTTPS and internal hosts

The URL must start with `https://`, because each request has the server key. The SDK accepts `http://` only for these hosts:

- `localhost`, and a name with no dot, for example the Docker Compose service `http://mothtrap:8080`.
- A name that ends in `.localhost`, `.test`, `.internal` or `.local`.
- A loopback or private address: `127.0.0.0/8`, `10.0.0.0/8`, `172.16.0.0/12`, `192.168.0.0/16`, `::1` and `fc00::/7`.

Link-local addresses (`169.254.0.0/16`, `fe80::/10`) need `https://`. The SDK does no DNS lookup for this check. If a name with no dot goes to a public address in your network, use `https://`. The URL must have no user name and no password.

## Choose what to report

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

The rules apply to automatic and to manual captures. For a rule of your own, use `before_send`. It gets the exception in `hint["exception"]` and the log record in `hint["log_record"]`:

```python
import mothtrap


def before_send(event, hint):
    record = hint.get("log_record")
    if record is not None and getattr(record, "expected", False):
        return None
    return event


mothtrap.init(before_send=before_send)
```

If an event is missing, set `MOTHTRAP_DEBUG=1` and read the cause in the log.

## Privacy defaults

By default, the SDK does not send:

- The email and the names of the user that it finds. The user of `set_user()` goes out as you give it, with no credentials.
- The request body, the cookies, the environment variables and the local variables.
- Request headers that are not in this list: `Accept`, `Accept-Language`, `Content-Type`, `Content-Length`, `Host`, `Origin`, `Referer`, `User-Agent` and `X-Request-Id`.

The IP address of the client goes out. To turn it off, set `send_user_ip=False`.

The scrubber replaces passwords, tokens, API keys, card numbers and email addresses with `[Filtered]`, in keys and in text.

- The scrubber cannot find each secret, for example a short token in a URL path. Remove it in `before_send`.
- In the user that you give, email addresses and phone numbers stay. See [Identify the user](#identify-the-user).
- `scrub_allow` applies everywhere. Never give it the name of a credential.

[Privacy](https://github.com/amedina068/mothtrap-python/blob/main/docs/privacy.md) has all the rules. [Event data](https://github.com/amedina068/mothtrap-python/blob/main/docs/event-data.md) has the content and the size limits of an event.

## When Mothtrap is down

The SDK sends from a background thread, so your app does not wait. It tries a failed batch again, 3 times at most. Then it drops the events and sends nothing for 60 seconds (`outage_pause`). The events of this pause are lost, and the log has one line.

At exit, the SDK waits 2 seconds at most (`shutdown_timeout`). [Sending](https://github.com/amedina068/mothtrap-python/blob/main/docs/sending.md) has the action for each answer of the server.

## Troubleshooting

The SDK writes its problems to the Python logger `mothtrap` with the prefix `[mothtrap]`.

| Log line, code or problem | Fix |
|---|---|
| "The SDK has no URL or no key" | Set `MOTHTRAP_URL` and `MOTHTRAP_KEY`, or give `url` and `key` to `init()`. |
| `missing_key`, `malformed_key` | Use the server key. It starts with `mts_`, or with `rbs_` if it is old. |
| `invalid_key` | The key is wrong or rotated. Rotate the key on the Keys page, then use the new key. |
| `key_disabled` | Enable the key on the Keys page, or use another key. |
| "The key is a browser key" | Use the server key (`mts_`). |
| "The key has a space, a control character or a non-ASCII character" | Copy the key again, with no line break. |
| `server_key_in_browser` | Find the proxy that adds an `Origin` header to the request. |
| `unknown_version`, or a `404` that is not from Mothtrap | Correct `MOTHTRAP_URL`, or update a server older than v0.4.0. |
| "The URL must start with https://" | Use `https://`, or an [internal host](#https-and-internal-hosts). |
| `rate_limited`, or "The server ... limits the events" | Raise the limit of the key, or lower `sample_rate`. |
| "The send to ... failed" | Read the cause in the line. The SDK sends again after the pause. |
| "The SDK stopped before it sent ..." | Read the cause in the line. If the server is slow, raise `shutdown_timeout`. |
| "The queue of the SDK is full" | Lower `sample_rate`, or raise `max_queue_size` or `max_queue_bytes`. |
| An event is missing | Set `MOTHTRAP_DEBUG=1`, and read the cause. |
| No event for `logger.exception()` | Set `logging_event_level=logging.ERROR`. |
| No breadcrumbs from `logging.info()` | Set the level of the logger to `INFO`, for example with `logging.basicConfig(level=logging.INFO)`. |
| No event for a failed Celery task or RQ job | See [Celery](#celery) and [RQ](#rq). |
| A Django event has no user | Read `request.user.pk` in a middleware, or call `mothtrap.set_user()`. |

## Support

| SDK | Python | Protocol | Oldest Mothtrap server |
|---|---|---|---|
| 0.2 to 0.6 | 3.10, 3.11, 3.12, 3.13, 3.14 | 1.3 | v0.4.0 |

Until version 1.0.0, the SDK also reads the old `RUSTYBAR_*` variables, and logs one warning for each.

## More

- [Changelog](https://github.com/amedina068/mothtrap-python/blob/main/CHANGELOG.md)
- [Contributing](https://github.com/amedina068/mothtrap-python/blob/main/CONTRIBUTING.md) and [releases](https://github.com/amedina068/mothtrap-python/blob/main/docs/RELEASING.md)
- [Security](https://github.com/amedina068/mothtrap-python/blob/main/SECURITY.md)

## License

MIT. See [LICENSE](https://github.com/amedina068/mothtrap-python/blob/main/LICENSE).

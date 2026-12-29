# Changelog

All notable changes to the `mothtrap` package are in this file. The format follows [Keep a Changelog](https://keepachangelog.com/en/1.1.0/). The package uses [Semantic Versioning](https://semver.org/).

## [Unreleased]

## [0.6.0] - 2026-12-28

In short:

- The scrubber finds more secrets, for example the URL of a webhook and a private key with no END line.
- In the data that your app writes, `code` and `key` with a usual value now stay visible, for example `code: "E1234"`. Version 0.5.0 filtered all of them. A random value with small letters, capitals and digits is still `[Filtered]`, and also a hash of 32 or more characters.
- A large event keeps its small values, for example the id of an order. A long text becomes `[Truncated]` when the event has more than about 200,000 characters.
- Some methods of `Scrubber` are gone. If your code uses `mothtrap.scrubber`, read "Removed".

### Security

- The secret in the webhook URL of Slack, Discord, Telegram, Zapier, Make or Microsoft Teams could go out in a message or in a URL. It is now `[Filtered]`. This also applies to `sig`, `key` and `token` in the URL of a Microsoft Teams workflow or of Google Chat, when JSON text has `\u0026` in place of `&`.
- The scrubber finds more secrets in a text: the value of a command option such as `--api-key x`, `Basic` credentials, the token of a Telegram bot, `Key (token)=(x)` in the message of a database, and all the cookies of a `Cookie` header.
- A private key with no END line is now `[Filtered]` also when other text is between its lines, for example the time of a log. A text that only names the BEGIN line stays.
- If a request body is text in a form that no rule reads, for example CSV text, and it has a word such as `password`, the full body becomes `[Filtered]`.
- The scrubber also reads the exceptions, the frames and the breadcrumbs that your code gives to `capture_event()` as a tuple.
- The scrubber reads the end of a long key and of a long header name. Before, a name with more than 200 characters could lose its last part, for example `_password`, and the value went out.

### Changed

- The scrubber now has the rules of the Mothtrap server. The tests run the cases of the server. The rules of version 0.5.0 that find more secrets stay.
- More data that is no secret stays: `True`, `None` and empty values, `token_type: "bearer"`, `max_tokens: 4096`, `session_driver: "redis"`, and `code` and `key` in the data that your app writes when the value is no random text.
- An object with the name `auth` or `session` keeps its fields. Only its sensitive fields and its random values become `[Filtered]`. Before, the full object became `[Filtered]`.
- **An event with very much text now has a limit.** The rules read about 200,000 characters of an event, 50,000 more of its request body, and 30,000 more of the other data of its request. A text that does not fit becomes `[Truncated]`. The small values of `extra`, of the contexts, of the breadcrumbs and of the local variables stay. Before, an event with many long texts could use some seconds.
- If a rule fails, the text becomes `[Filtered]`, and the event still goes out.
- An email address in a text still becomes `[Filtered]`. In the user, in the headers and in the fields of a request body, it still stays.
- In the user, the name in a login with a password stays, for example `admin:[Filtered]@proxy:8080`.

### Removed

- `Scrubber.scrub()`, `rule()`, `scrub_item()`, `filter_json_keys()`, `scrub_card_numbers()`, `scrub_name()`, and the functions and constants of `mothtrap.scrubber` with keys and words: `normalize_key()`, `split_key()`, `squash_key()`, `DEFAULT_WORDS`, `SDK_WORDS`, `KEY_WORDS`, `PART_WORDS` and `LAST_PART_WORDS`. The documentation did not name them.

## [0.5.0] - 2026-12-24

### Changed

- CAUTION: Each field that your code gives to `set_user()` now goes out: `email`, `username`, `name`, `ip_address` and your own fields, for example `phone` or `first_name`. Before, the SDK removed these fields without `send_user_email`, `send_user_name` or `send_user_ip`. It changed a phone number, an address, a birth date and an email address in another field to `[Filtered]`.
- CAUTION: Do not give a full row of a database as a dict to `set_user()`, because each column goes out. Select the fields, for example `set_user({"id": row["id"], "username": row["username"]})`.
- The events now have the IP address of the client by default. To turn it off, set `send_user_ip=False`.
- `send_user_ip` does not send the header `X-Forwarded-For` any more. If you want this header, add it to `request_headers`.
- Before you upgrade, read each call of `set_user()` in your code. If a field must not go to Mothtrap, do not give it.
- Credentials in the user are still `[Filtered]`, also in nested fields. The rules for the values now also apply to `email`, `username` and `name`.
- `send_user_email` and `send_user_name` apply only to a user that the SDK finds itself. An `ip_address` that you give wins over the address of the request. Before, `send_user_ip` replaced your address.
- If you give an object that is not a dict to `set_user()`, for example a Django model, only its `id` goes out. With `debug`, the log tells it. To send more fields, give a dict.
- `set_user(None)` also removes the user of the global scope and the user that the SDK finds. Before, the event had the user of `request.user`. The event keeps the IP address of the request.
- If a task or a thread still runs after the end of its request, its events have no URL, no route and no IP address. Before, the consumer of a queue sent the URL of the request that started it. The data that your code gave stays. A thread with `bind_scope()` keeps all the data.
- In Flask and Django, a transaction that your code sets wins over the route, also when you set it before the request. An event in `isolation_scope()` has no route.
- The `id` of the user goes out as a string. If `before_send` compares `event["user"]["id"]` with a number, change it. The server already stored a string.
- A dict in `name`, for example `{"first": "Ana"}`, goes into `user.data`.

### Added

- If your code gives no user, the Flask integration sends the `id` of the user that Flask-Login loaded. It starts no database query, also after a commit of SQLAlchemy. If this `id` is an email address, it goes out only with `send_user_email`. To send no user, call `set_user(None)` in the request.
- `set_user()` in a `def` dependency of FastAPI works. It also works in a dependency behind an `@app.middleware("http")`. Before, the event of the error had no user.
- `set_user(row)` with a row of `sqlite3` sends its `id`.

### Security

- The full user info of a URL becomes `[Filtered]` in the user, in messages and in the other texts. The SDK now also finds `https://TOKEN@host`, `admin:PASSWORD@proxy:8080` and `//admin:PASSWORD@proxy`. It also finds a password with a `/` or an `@`.
- `postgres://app:PASSWORD@db` becomes `postgres://[Filtered]@db`. Before, the result was `postgres://app:[Filtered]@db`. If a message has such a URL, Mothtrap can make a new issue for it.
- The rules for a text also read a percent-encoded text. If it has a secret, no part of it goes out.

## [0.4.1] - 2026-12-24

### Added

- The RQ integration, for RQ 1.16 and later. `init()` turns it on when the app imported RQ before. A failed job makes one event with `handled` false, when no retry is left. Each job has its own scope with the function name as the transaction, the tag `rq_job_id` and the context `job`. It never sends the arguments of a job.
- A lost child process of RQ makes one event, when the main process of the worker calls `init()`.

### Fixed

- **Security:** a small text could fill the memory of the app. The scrubber of 0.4.0 reads JSON in JSON, and each level doubles the backslashes of the result. A text of 1,990 characters with 20 levels needed 165 MB, for example in `set_extra()` or in `extra` of `logging`. The scrubber now reads 4 levels, and a deeper JSON text becomes `[Filtered]`. The size of the result also has a limit. Versions before 0.4.0 do not have this fault.
- The scrubber reads the value of a key that is not sensitive. Before, a URL kept its secrets in a text such as `url='https://host/?api_key=value'`, `{"url": "..."}` or JSON in JSON. The text of such an event changes, so it can make a new issue.
- The scrubber keeps these usual keys: `className`, `businessName`, `accessNumber`, `goodsName`, `authentic`, `possession`, `assessId`, `secretary` and their similar forms. Before, it found `ssn`, `dsn`, `auth`, `session`, `sessid` or `secret` in them.
- A captured exception and its local variables no longer stay in memory until the garbage collector runs.
- The default worker of RQ ends its child process with `os._exit()`, and the events of the job were lost. The child now sends them first. When Mothtrap is down and the main process of the worker calls `init()`, only the first child waits, for `shutdown_timeout` or less.
- When Mothtrap is down, only the first child process of a Celery worker waits. Before, the next child waited too when the SDK dropped the event of the first child before the end of `shutdown_timeout`.
- `capture_event()` cuts the long texts of your event before the scrubber reads them, for example `request.url` at 2,048 characters and a message at 8,192. It keeps 10 exceptions and 250 frames. These are the limits of the protocol. Before, the full text went out.
- The SDK no longer stops the time limit of an RQ job. Before, a call of the SDK caught the exception of the time limit when it came at that moment, and the job did not end.
- With `logging_event_level`, the log line of RQ about a failed job no longer makes an event, because the integration sends the exception. This is a new issue. The line had the arguments of the job in `extra`. The lines of `rq.worker` with these arguments also give no breadcrumb.
- An uncaught exception makes an event when a library replaces `sys.excepthook` after `init()`, as Typer and `rich.traceback` do. The SDK captures it at the exit.
- `MothtrapHandler`, `logging_event_level` and `logging_breadcrumb_level` take a level name, for example `"ERROR"`. Before, a name in `dictConfig` stopped the app at its start.
- `flush()` and `close()` return `False` when Python cannot start the thread of the SDK, and the log has the cause. Before, they returned `True` and the events were lost.

## [0.4.0] - 2026-12-24

### Added

- The options `ignore_messages`, `ignore_transactions` and `ignore_loggers` drop the events that match a text or a compiled pattern. An ignored logger also gives no breadcrumbs.
- The option `min_level`: the lowest level of the events that go out.
- The option `tags`: the tags of all the events. A new request or task keeps them.
- The option `scrub_allow`: key names that the scrubber does not filter. The rules for the values, for example for a card number or a token with a known form, still apply. `scrub_fields` wins over it.
- The scrubber removes a private key in the PEM form from free text.
- The environment variables `MOTHTRAP_ENABLED` and `MOTHTRAP_DEBUG`. An argument of `init()` wins over them.
- The context `exception` has the small fields of an exception: `code`, `errno`, `syscall`, `status`, `statusCode`, `status_code`, `sqlstate` and `pgcode`. It takes numbers, booleans and texts of 64 characters or less, and it runs no code of your class.
- The option `send_exception_properties` adds the other fields of an exception to this context. It is off by default. It never sends a field with one of these words: `config`, `request`, `req`, `response`, `resp`, `headers`, `body`, `content`, `doc`, `history`, `args` and `kwargs`. An example is `responseBody`. A plain `request_id` goes out.
- The notes of an exception (`add_note()`) go out in `extra.notes`.
- The values in `extra=` of a log call go out in `extra` of the event. If the scope has a value with the same name, the value of the log call gets the prefix `log_`.
- The text of a log record with an exception goes out in `extra.log_message`.
- `before_send` gets the log record of an event in `hint["log_record"]`.
- If an event is larger than 1 MiB, the SDK removes these new values before the data that your code set.
- With `debug`, the SDK logs one line for each event that does not go out, with the cause. The line has no data of the event.
- An event that your code captures in an endpoint of FastAPI or Starlette has the route as its transaction. Before, only an event of an unhandled exception had it.
- The Celery integration, for Celery 5.3 and later. `init()` turns it on when the app imported Celery before. Each task has its own scope with the task name as the transaction, the tag `celery_task_id` and the context `job`. It never sends the arguments of a task.
- A failed Celery task makes one event with `handled` false, also when `logging_event_level` is set. `Retry`, `Ignore`, `Reject` and the exceptions in `throws` make none. Before, an app without `logging_event_level` got no event.
- A hard time limit and a lost child process of Celery make one event each.
- A child process of Celery sends its events before it ends, also with `--max-tasks-per-child=1`. When Mothtrap is down, only the first child waits, for `shutdown_timeout` or less.
- An asyncio task that fails and that no code awaits makes one event, with the mechanism `asyncio` and `handled` false. The event has the global scope only, because Python tells about the task later. The option `asyncio_task_errors=False` turns it off. The SDK does not change the exception handler of the loop.
- `bind_scope(function)` gives the current scope to a function that runs in another thread. An exception that ends the thread has this scope too.
- `init()` logs one line if uWSGI runs with no threads, because no event can go out before the process stops.

### Changed

- With `logging_event_level`, the event of a failed asyncio task that no code awaits has `handled` false and no data of the current scope. Before, `handled` was true.
- With `logging_event_level`, the event of a failed Celery task had `handled` true and the text of the log line. It now comes from the exception only, and a time limit or a lost child process groups by the task name. Thus Mothtrap can make a new issue for it.
- In a Celery worker, the lines of `get_task_logger()` are now breadcrumbs or events, as the lines of other loggers are.
- The ignore rules apply before `sample_rate`.
- A field of the user that the protocol does not know, for example `plan`, goes out in `user.data`. Before, the SDK removed it.
- A name, an email address and an IP address in these custom fields, for example `first_name`, need `send_user_name`, `send_user_email` and `send_user_ip`. A phone number, an address and a birth date become `[Filtered]`, unless `scrub_allow` has the key. The rules read English and Spanish names, also with no separator (`phonenumber`, `dateofbirth`), and apply also with `scrub=False`.
- A `user.data` that your code wrote obeys the same rules. Before, its `email`, `name`, `username`, `ip` and `ip_address` went out with no option.
- The scrubber keeps the values of usual keys: `author`, `author_id`, `authors`, `token_count`, `session_minutes`, `country[code]`, `error.code`, `sort[key]`, `cache.key` and similar keys. Before, they became `[Filtered]`.
- The scrubber filters more keys, as the PHP SDK does: `access_code`, `security_code`, `verification_code`, `recovery_code`, `passphrase`, `credential`, `encryption_key`, `license_key`, `clave`, `contraseña`, `passcode`, `card_number` with no `_`, keys with `cvc`, and keys that end with `pass`, for example `db_pass`. It also reads the words of `dbPass`, `cardNumber`, `PINs` and `otp2`.
- The scrubber also filters `sID`, `pIN`, `oTP`, `x-sIg`, and a usual word with a secret word directly after it, for example `authorsecret`.
- A text in `extra`, a context or a breadcrumb that is JSON gets the same key rules as a dict, and also the rules for the full text. Before, a number such as `{"pin": 1234}` stayed. If the scrubber filters a part of such a text, the text goes out as JSON with no spaces.
- A number that starts with 0, 1 or 20 goes out. Before, the scrubber took about 1 of 10 such numbers, for example a time in milliseconds, for a card number.
- In a message, a log line or another free text, the scrubber also filters the value of `password: value1` and of the headers `Authorization`, `Cookie`, `Set-Cookie` and `X-Api-Key`, the values of JSON inside JSON (`\"password\":\"x\"`) and the password of a URL with escaped slashes (`https:\/\/user:password@host`).
- These rules can change the text of a message: the new key names, the new forms, and the numbers that now stay. Thus Mothtrap can make a new issue for such a message.
- The message of `MaxRetriesExceededError` of Celery has no task arguments. Before, the arguments went out in the text. Mothtrap can make a new issue for this failure.

### Fixed

- The SDK cut a long text before the scrubber read it. A cut inside a URL with a password showed a part of the password.
- The scrubber took the digits of about 1 of 500 UUIDs for a card number, and changed the UUID.
- The SDK kept the `SoftTimeLimitExceeded` of Celery when it rose in a line of the SDK. Then the task ran until its hard limit.

## [0.3.0] - 2026-12-24

### Added

- The child processes of `multiprocessing` and of `ProcessPoolExecutor` send their queued events before they end. The SDK also captures the exception that ends a `Process`, with the mechanism `multiprocessing`. Before, these events were lost.
- The ASGI middleware sends the queued events when the server stops. Before, uvicorn and gunicorn lost the events of the last 5 seconds at a `SIGTERM`.
- The ASGI middleware captures an exception that an error handler of Starlette or FastAPI answers with the status 500, for example `HTTPException(500)`. The event has `handled` true. If the app has a middleware with `@app.middleware("http")` or a `BaseHTTPMiddleware`, the SDK does not see the exception. The README has a handler for that case.
- The scrubber removes the API keys of Stripe, OpenAI, Anthropic, GitHub, AWS, Slack, Google and GitLab from free text.
- An event of a log record with no exception has the frame of the log call. With `stack_info=True`, it has the full stack.

### Changed

- The ASGI middleware does not send `ClientDisconnect`, `WebSocketDisconnect`, `asyncio.CancelledError` and `GeneratorExit`. They are the normal end of a connection or of a request.
- The transaction of a FastAPI or Starlette route has the prefixes of its routers and mounts, for example `GET /api/v1/users/{id}`. Before, it was `GET /users/{id}`. If the prefix of a mount is not certain, the transaction has only the route of the mounted app.
- The text rules of the scrubber also apply to `extra`, the contexts, the data of the user and of the breadcrumbs, and the local variables. Thus the password of a URL and an email address there become `[Filtered]`.
- One exception object that the app raises again in a new request sends a new event. Before, only its first capture sent an event.
- The app can use one object of `new_scope()` or `isolation_scope()` more than one time, also in many threads or tasks at the same time. Before, the second use raised an error.
- A `QuerySet` of Django in the event data is a text such as `[QuerySet of shop.models.Order]`, not its rows. A model is its class and its primary key, for example `[shop.models.Order 7]`, not its `str()`. If the key is not an `int` or a `uuid.UUID`, the text has only the class.
- The README tells to add the ASGI middleware last. Before that, the SDK did not see the errors of the other middleware.

### Fixed

- `new_scope()` and `isolation_scope()` raised a `ValueError` into the app when the block ended in another context. A FastAPI dependency with `yield` and an async generator do that.
- On Python 3.11 and later, a frozen dataclass exception in `new_scope()`, in `isolation_scope()` or in a request became a `FrozenInstanceError`. The app now gets its own exception.
- `set_user()` with a UUID, a `Decimal` or an `ObjectId` as the id removed the user from the event. The SDK now sends the text of the id. For another object, it sends no id and logs one line.
- One value with a failing class, or an integer with more than 4,300 digits, removed the full event. The value is now the name of its type.
- A frozen dataclass exception sent two events. An exception class with its own `__getattr__` sent no event.
- When `before_send` dropped an event, a later capture of the same exception did nothing.
- The mark of a captured exception went to the parent process of a `ProcessPoolExecutor`, so the parent could not capture the exception.
- The SDK started a database query for a `QuerySet`, a model or a lazy object of Django in the event data.
- A mapping with a slow read had no time limit. It now shares the 0.1 seconds of the `repr()` calls.
- On Python 3.10, an event of an `ExceptionGroup` from the package `exceptiongroup` did not have the exceptions of the group.
- The WSGI middleware hid the file wrapper and the one-item list from the server. Thus the server did not use `sendfile` and did not set `Content-Length`.

## [0.2.0] - 2026-12-23

The SDK does not slow down, stop or change the app, also when Mothtrap is down. This release has breaking changes. It speaks protocol 1.3, as 0.1.0, and works with Mothtrap server v0.4.0 and later.

### Added

- The outage pause. When a send fails and no retry remains, the SDK drops the events and opens no connection for 60 seconds. Then one request with no retry tests the server. The SDK logs one line for each pause.
- The option `outage_pause`: the length of the pause in seconds.
- The option `max_queue_bytes`: the size limit of the queue. The default is 10 MiB. Before, 500 large events used more than 500 MB of memory.
- The contract driver runs the outage scenarios of the `mothtrap-protocol` tag `protocol-v1.3.2`. It declares the capabilities `outage_pause` and `background_queue`.
- One log line at the exit when events are left: their number, the host and the cause.
- `SendState.dropped` also counts the events that a full queue or an outage pause dropped.

### Changed

- **Breaking:** The Django integration does not send `Http404`, `PermissionDenied`, `SuspiciousOperation`, `BadRequest` and `MultiPartParserError`. This also applies to the records of the `django` loggers when `logging_event_level` is set. To send such an exception again, call `mothtrap.capture_exception(error)` in the view or in the error handler, or log it with `exc_info` on a logger of the app.
- **Breaking:** The Django integration never starts a database query to find the user. An event has a user only when the app read `request.user` before the error.
- **Breaking:** `init()` adds no handler to the root logger. It wraps `logging.Logger.callHandlers`.
- **Breaking:** `timeout` is the limit of the full request, not of each read. The maximum is 10 seconds.
- **Breaking:** If `before_send` or an event processor raises, the SDK drops the event. Before, it sent the event as it was. If `before_breadcrumb` raises, the SDK drops the breadcrumb. The function can be the one that removes private data. The SDK logs one line with the type of the exception, and not its text.
- `401`, `403`, `404` and `405` turn off the client only when the answer has a Mothtrap error code. Else an outage pause starts.
- A `2xx` with no valid Mothtrap body, a redirect, and a `5xx` such as `522` start an outage pause.
- An answer with a body over 64 KiB is not from Mothtrap. If an answer has no Mothtrap error code, the SDK uses at most 1 hour of its `Retry-After`.
- If a `5xx` has a `Retry-After` over `max_retry_wait`, the SDK does not retry early. It starts an outage pause for that time.
- The exception hooks capture the exception, then they call the hook of the app, and they do not wait for the send. Thus the traceback is not late.
- A key with a space, a control character or a non-ASCII character turns the SDK off and gives one log line.
- A rate limit gives one log line with the length of the wait, also with `debug` off.
- A second `init()` does not wait for the events of the old client.
- All the `repr()` calls of one event share 0.1 seconds. After that, each other object becomes `[Truncated]`.
- When the SDK drops an event because of a pause, a rate limit, a full queue or the sample rate, it does not build the event and does not format the log record.
- The SDK caches the scrubbed source lines, and it builds only the 250 frames that it sends.

### Fixed

- `logging.basicConfig()` after `init()` had no effect. An app with no logging setup lost its warnings, and Flask lost its tracebacks.
- The scrubber took a time that grew with the square of the text length for some texts, for example a long hexadecimal string. It stopped all the threads of the app in that time. The new rules remove the same values in a linear time.
- A child process waited forever when another thread of the parent held a lock of the SDK during `os.fork()`.
- The process waited up to 4 seconds at exit after an uncaught exception. It now waits up to 2 seconds in total, and not at all during a pause.
- If the garbage collector ran a `__del__` method that logs on the background thread, all the threads of the app could stop. asyncio has such a method: it logs "Task exception was never retrieved".
- On Python 3.10 and 3.11, a `__del__` method that logs could crash the interpreter. The garbage collector ran it inside `ContextVar.set()`.
- A `__del__` method or a signal handler that called `init()`, `flush()` or `close()` could wait for a lock that its own thread held.
- With `gunicorn --preload -k gevent`, the first captured error stopped the worker process.
- A server that sent its answer one byte at a time held the background thread with no limit.
- `Mothtrap-Rate-Limits` entries over 300 seconds were cut to 300 seconds.
- A `Retry-After` that is not a whole number or a date is ignored.
- After a `RecursionError` in a capture, the SDK sometimes sent no more events from that thread. An asyncio task that `before_send` started never sent an event.
- The key never goes into a log line of the SDK, also when an HTTP library puts it into an error text.
- When the `str()` of a dict key fails, the SDK does not send the value of that key, because the scrubber does not know the name.
- A log line of the SDK never becomes an event, also when `logger` is a logger of the app.
- An exception with a `__str__` that fails, a `__repr__` that calls `sys.exit()`, a very deep JSON body and a capture near the recursion limit made the SDK throw into the app.

## [0.1.0] - 2026-12-22

The first version of the Python SDK. It speaks protocol 1.3 and sends `event` items, so it works with Mothtrap server v0.4.0 and later. Python 3.10 to 3.14.

### Added

- `mothtrap.init()` with the option names of mothtrap-php: `url`, `key`, `environment`, `release`, `before_send`, `sample_rate`, `send_user_email` and more. The SDK reads `MOTHTRAP_URL`, `MOTHTRAP_KEY`, `MOTHTRAP_ENVIRONMENT` and `MOTHTRAP_RELEASE`, and the old `RUSTYBAR_*` names as a fallback.
- `capture_exception()`, `capture_message()`, `capture_event()`, `add_breadcrumb()`, `set_user()`, `set_tag()`, `set_tags()`, `set_context()`, `set_extra()`, `set_fingerprint()`, `set_transaction()`, `set_level()`, `flush()`, `close()` and `last_event_id()`.
- Scopes in a `contextvars.ContextVar`: each thread, asyncio task and request has its own user and breadcrumbs. `new_scope()`, `isolation_scope()` and `get_global_scope()`.
- A background thread that sends the events in batches, with a bounded queue. A full queue drops the new event and writes a debug log. At exit, the SDK sends the queued events for up to `shutdown_timeout` seconds.
- The transport obeys the protocol: the retries with full jitter, `Retry-After`, `Mothtrap-Rate-Limits` and `Rustybar-Rate-Limits`, the split on `413`, the turn-off for 10 minutes on `401`, `403`, `404` and `405`, and gzip for a body larger than 1 KiB. It never follows a redirect.
- `sys.excepthook` and `threading.excepthook` capture the uncaught exceptions. The option `register_error_handlers` turns them off.
- Frames with the qualified function name, the module, the relative file and the line. An in-app frame also has 5 source lines. Local variables only with `include_frame_vars`.
- `in_app` only for a frame that matches an entry of `in_app_include` or `in_app_exclude`. An exclude entry wins. A frame that matches no entry has no `in_app`, and the server applies its own rule. Without a match, the SDK decides locally which frames get source lines, and it does not send that decision.
- The exception tree of protocol 1.3. The SDK walks the exceptions depth first: an exception, then the members of its group, then `__cause__` or `__context__`. Each linked exception has `mechanism.source`, `exception_id` and `parent_id`. An exception group has `is_exception_group` true. The list has at most 10 exceptions.
- A `logging` handler. A record becomes a breadcrumb from `logging_breadcrumb_level` and an event from `logging_event_level`.
- WSGI and ASGI middleware, a Django middleware and app config, and a Flask integration. FastAPI and Starlette use the ASGI middleware.
- The privacy defaults and the scrubber of mothtrap-php: only `user.id`, a header allow list, no cookies and no request body by default.
- `MemoryTransport` for the tests of an app.
- The contract driver `python-plain`. It passes 33 scenarios of the `mothtrap-protocol` tag `protocol-v1.3.0` against the reference server. It declares the capabilities `exception_source`, `exception_group` and `in_app_rule`.

# Integrations

The [README](../README.md#frameworks) has the setup of each framework. This page has the details.

## Django

- Each request has its own scope. The transaction is the route, for example `POST /orders/<int:order_id>/`.
- If your code gives no user, the id comes from `request.user`. The SDK starts no database query, so an event has this id only when your app read `request.user` before the error.
- The SDK does not send `Http404`, `PermissionDenied`, `SuspiciousOperation`, `BadRequest` and `MultiPartParserError`. It also does not send them from the loggers of Django. To send one, call `mothtrap.capture_exception(error)`.
- The middleware is sync only. Django runs it in a thread for an async view.

## Flask

- The transaction is the URL rule, for example `GET /orders/<int:order_id>`.
- If your code gives no user, the id comes from the field `id` of the user that Flask-Login loaded. After a commit, SQLAlchemy removes this field. The SDK then reads the primary key that SQLAlchemy keeps, with no query. If the user has no field `id`, call `mothtrap.set_user()`. With `debug`, the log tells it one time.

## FastAPI and Starlette

- The middleware sends the exceptions that the app does not handle, and an exception that a handler answers with the status 500.
- It does not send the end of a connection (`ClientDisconnect`, `WebSocketDisconnect`) or a cancelled request.
- The transaction is the route template with the prefixes of its routers and mounts, for example `GET /api/orders/{order_id}`. If the prefix of a mount is not certain, the transaction has only the template of the mounted app.
- The SDK finds no user. Call `mothtrap.set_user()` in a dependency or in the view. This also works in a `def` dependency, and behind an `@app.middleware("http")`.
- If two tasks of one request give different users, the error of the request has no user. The user of a task or of a `def` dependency goes into the error of the request, but not into the messages of other tasks. To give a user to one task only, use `with mothtrap.new_scope():` in the task.
- You can also wrap the app at the end of the module: `app = MothtrapASGIMiddleware(app)`.
- When the server stops, the middleware sends the queued events. A server or an app with no ASGI lifespan, for example Django on uvicorn, can lose the events of the last 5 seconds.

## Celery

The integration works with Celery 5.3 and later, and with the pools prefork, threads, solo and gevent.

- A failed task makes one event. The transaction is the task name, and the tag `celery_task_id` has its id.
- `Retry`, `Ignore`, `Reject` and the exceptions in `throws` make no event. A task with retries makes one event, when no retry is left.
- Each task starts with a clean scope. It has the tags from the start of the worker, and the data that a receiver of `task_prerun` sets.
- Do not call `init()` only in `worker_process_init`. Then a hard time limit or a lost child process makes no event.
- If `on_failure()` of your task captures or logs a hard time limit, you get two events. Remove your own capture.
- An event for a killed child process comes 10 seconds later.
- A task that calls `sys.exit()` makes an event only in the pool prefork of Celery 5.7 and later.

## RQ

The integration works with RQ 1.16 and later, and with `Worker`, `SimpleWorker` and `SpawnWorker`.

- Import `rq` before you call `init()`. If you cannot, for example in the settings of Django, add `from mothtrap.integrations import rq; rq.setup()` after `init()`.
- A failed job makes one event. The transaction is the function name, and the tag `rq_job_id` has the id of the job. A job with retries makes one event, when no retry is left.
- Each job starts with a clean scope. It has the tags that the worker process set before the job.
- A child process sends its events before it ends. When Mothtrap is down, only the first child waits, for `shutdown_timeout` or less.
- `SpawnWorker` starts a new Python for each job. Call `init()` also in the module of the job. When Mothtrap is down, each failed job waits for `shutdown_timeout` or less.
- If only the module of the job calls `init()`, a lost child process makes no event, and each child waits when Mothtrap is down.
- The SDK drops the log lines of `rq.worker` that have the arguments of a job.
- A job that returns `Retry` makes no event.

## asyncio

A task that fails and that no code awaits makes one event, when Python removes the task. The event has only the data of the global scope. If your app has its own exception handler on the loop, capture the exception there.

## Uncaught exceptions

If a library replaces `sys.excepthook` after `init()`, as Typer and rich do, the SDK captures the exception at the exit of the process.

## Tasks after the end of a request

If a task still runs after the end of its request, its events have no data that the SDK reads from the request: the URL, the headers, the route, the IP address and the user that the SDK finds. The data that your code gave to the scope stays, for example the user and the tags. A thread with `bind_scope()` keeps all the data.

## Threads

On Python 3.14, an exception that ends a thread has the scope of the thread only with `bind_scope()`.

The global scope applies to all threads. Change it at startup with `mothtrap.get_global_scope()`, before the app starts its threads.

## multiprocessing

Call `init()` when Python imports the main module, and not only under `if __name__ == "__main__"`. With `spawn` and `forkserver`, the child imports the module again and needs its own `init()`.

- A child process sends its queued events before it ends. The SDK also sends the exception that ends a `Process`.
- An exception of a pool task goes to the parent. The SDK sends it only when your code calls `capture_exception()`.
- `Pool.terminate()`, and the end of a `with Pool()` block, can lose the events of the last 5 seconds. Call `mothtrap.flush()` at the end of the task, or call `pool.close()` and `pool.join()` before the end of the block.
- After `os.fork()`, call `mothtrap.flush()` before `os._exit()`.

## gevent

The SDK works with gevent, also when gevent replaces the threads after `init()`, for example with `gunicorn --preload -k gevent`.

## Signals

The [README](../README.md#signals) has the signal handler for a script or a worker.

- Do not call `sys.exit()` in the handler when the app uses a `multiprocessing.Pool`. The exception can stop a worker at any line.
- If a hook of your app calls `os._exit()`, call `mothtrap.flush()` in that hook first.

## Logging

- A record with `exc_info`, for example from `logger.exception()`, sends the exception. If the SDK already sent that exception, the record sends nothing more.
- The values in `extra=` of the log call go into `extra` of the event.
- The event keeps the `%s` template of the record, so Mothtrap groups the events of one log call.
- The level of each logger applies first. The SDK does not get a record that its logger drops.
- To turn the integration off, set `logging_breadcrumb_level` and `logging_event_level` to `None`.
- A level can be a number or a name, for example `"ERROR"` in the `dictConfig` of `MothtrapHandler`.
- The SDK wraps `logging.Logger.callHandlers`. It adds no handler to the root logger, and `close()` removes the wrapper.

# Event data

## Limits

- A value stops at depth 5, at 1,024 characters for each string and at 100 keys for each dict or list.
- An event has 1 MiB at most. If it is larger, the SDK removes data in this order: the fields and the notes of the exception, the local variables, the request body, the old breadcrumbs, `extra` and the source lines.
- The SDK drops a capture inside `before_send`, an event processor or the logging handler.

## Frames

- The function is the qualified name, for example `Cart.total`.
- An in-app frame has source lines. A frame of `site-packages`, `dist-packages` or the standard library has none.
- An entry of `in_app_exclude` wins over an entry of `in_app_include`. If a frame matches no entry, the server decides.

## Exceptions

- The SDK sends the causes, the contexts and the members of an `ExceptionGroup`, 10 exceptions at most.
- Python 3.10 has no exception groups. There, the SDK knows the groups of the package `exceptiongroup`.
- The context `exception` has the fields `code`, `errno`, `syscall`, `status`, `statusCode`, `status_code`, `sqlstate` and `pgcode`.
- `extra.notes` has the notes of `add_note()`.
- A second capture of the same exception object does nothing, until a new request or `isolation_scope()` starts.

## Objects

- An object of Django starts no database query. A `QuerySet` becomes `[QuerySet of shop.models.Order]`. A model becomes `[shop.models.Order 7]`. If its primary key is not an `int` or a `uuid.UUID`, the event has no key.
- The SDK cannot stop a query in your own code, for example in a `repr()` or in the `str()` of an exception.
- The id in `set_user()` can be a `str`, an `int`, a `uuid.UUID`, a `decimal.Decimal` or an `ObjectId`. It goes out as a string. In the dict, give `user.id` as the id, not `user`.

A server with a protocol before 1.3 reads the exceptions as a chain and not as a tree.

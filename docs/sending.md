# Sending

The SDK sends from one background thread. It sends a batch at 50 events, at 1 MiB of JSON, 5 seconds after the first event, or at `flush()`.

## Answers of the server

| Answer | What the SDK does |
|---|---|
| `202`, `422` | Done. It never sends a rejected event again. |
| A network error, a timeout, `408`, `500`, `502`, `503`, `504` | Tries again 3 times, after a random wait of up to 1, 2 and 4 seconds, or after `Retry-After`. Then an outage pause starts. |
| Another `5xx`, for example `522` of a proxy | Starts an outage pause. |
| A `2xx` or a redirect that is not from Mothtrap | Starts an outage pause. The SDK never follows a redirect. |
| `401`, `403`, `404`, `405` with no Mothtrap error code | Starts an outage pause. |
| `401`, `403`, `404`, `405` with a Mothtrap error code | Turns off for 10 minutes and logs one error. |
| `429` | Waits for `Retry-After` when it is `max_retry_wait` or less, then tries again. For a longer time, it drops the batch and the new events until the end of the time. |
| `413` | Splits the batch in two halves one time. |
| `400`, `415` | Drops the batch and logs one error. |

The requests and the waits of one batch take 15 seconds at most.

## The outage pause

1. The SDK drops the events in the queue. It never sends them later.
2. During the pause, it drops each new event and opens no connection.
3. After the pause, the next send is one request with no retry. If it fails, a new pause starts.

If the server asks for a longer wait, the longer wait applies. The start of a pause writes one line:

```text
[mothtrap] The send to errors.example.com failed. The cause is the answer 503 cannot_store. The SDK drops all events for 60 seconds.
```

## The end of the process

The process waits for `shutdown_timeout` at most, one time. During a pause, it does not wait. If events are left, the SDK writes one line:

```text
[mothtrap] The SDK stopped before it sent 3 events to errors.example.com. The cause is a timeout. The SDK does not send them later.
```

A process that ends with `os._exit()` or a signal writes no line. See [Signals](../README.md#signals).

After `os.fork()`, the child does not send the queued events of the parent.

## The work in the thread of your app

Your app builds each event in its own thread. This part reads the stack and the source lines, serializes the values and removes the secrets. It also runs `before_send`, `before_breadcrumb` and the `repr()` of your objects.

All the `repr()` calls of one event share 0.1 seconds. After that, each other object becomes `[Truncated]`. The SDK cannot stop one slow `repr()` call.

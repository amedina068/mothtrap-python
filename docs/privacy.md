# Privacy

[Privacy defaults](../README.md#privacy-defaults) has the short list. This page has the rules of the scrubber.

## The user

[Identify the user](../README.md#identify-the-user) has the main rules.

- The user that your code gives goes out complete. The SDK takes away only the credentials: the rules for the keys and the values of this page apply, but not the rule for email addresses.
- The digits of `id` and of `username` are never a card number. This also applies to a field with the name of a phone, for example `phone` or `mobile_number`, if its value has the form of a phone number. The other rules apply to these fields. Another field can have an id with 13 to 19 digits. One of ten such ids has the form of a card number, and becomes `[Filtered]`.
- The user that the SDK finds has only its `id`. `send_user_email` and `send_user_name` add the other fields.
- If the `id` that the SDK finds is an email address, it goes out only with `send_user_email`. If it is a secret, it does not go out.
- The events of a request have the IP address of the client. To turn it off, set `send_user_ip=False`, or add `ip_address` to `scrub_fields`.
- After `set_user(None)`, the event has only the IP address of the request.
- With `scrub=False`, `user.data` goes out as you give it. A credential next to `data` still becomes `[Filtered]`.

## The request

- `Authorization`, `Cookie`, `Set-Cookie` and `Proxy-Authorization` go out only if you add them to `request_headers`.
- `X-Forwarded-For` goes out only with its name in `request_headers`.
- A long part of a URL path becomes `[Filtered]`: 32 or more letters, digits, `-` and `_`, with one digit or more. A UUID stays. A shorter token stays. If your routes have short tokens, remove them in `before_send`.

## Exceptions

`send_exception_properties` sends all the fields of an exception. It never sends a request, a response, a config, a `doc`, a `content` or the arguments of a call.

## Keys that the scrubber filters

The SDK has the rules of the Mothtrap server. The tests of the SDK run the cases of the server. The SDK also keeps the rules that version 0.5.0 had, so it can filter more than the server.

The value of a sensitive key becomes `[Filtered]`. Upper case, `-`, `_` and camel case make no difference, for example `dbPass`.

| Rule | Words |
|---|---|
| The key contains the word | `password`, `token`, `secret`, `session`, `cookie`, `signature`, `jwt`, `bearer`, `sessid`, `credential`, `passcode`, `access_code` and more |
| The word is a whole part of the key, for example `otp_code` | `sig`, `otp`, `pin`, `sid`, `cvc` |
| The key contains the word, but not in a usual name such as `className` or `goodsNumber` | `ssn`, `dsn` |
| The word is the last part of the key | `pass` |
| The word is the whole key or its last part, for example `user[code]` | `clave`. In the request, also `code` and `key` |

These values stay:

- `True`, `False`, `None` and an empty value.
- The value of a usual key, for example `author`, `className`, `possession`, `secretary`, `status_code`, `error.code` and `sort[key]`. The file [`tests/keys.json`](../tests/keys.json) has more examples.
- The value of a key that tells about a secret, when the value looks like no secret. Examples are `token_type: "bearer"`, `max_tokens: 4096` and `session_driver: "redis"`. If the value looks like a token, it becomes `[Filtered]`.
- In an object such as `session` or `auth`, the fields that are not sensitive. In these two objects, a random text of 16 or more characters also becomes `[Filtered]`, for example `login_web_59ba36` in the session. The value of a field that ends in `_id` stays, for example `payment_intent_id`.
- `code` and `key` in the data that your app writes, for example in `extra`. If the value is a random text of 16 or more characters, or a hash of 32 or more characters, it becomes `[Filtered]`. A random text has a small letter, a capital and a digit in no order. It can also have punctuation, for example `4/0AX4XfWhz…`. A UUID, a date and the name of a file are not random texts. In the data of an OAuth request, for example next to `grant_type`, `code` always becomes `[Filtered]`.

If the name of a context is a sensitive key, for example `password`, each field of the context becomes `[Filtered]`.

`scrub_fields` adds words. `scrub_allow` keeps the exact name of a key, and upper case, `-` and `_` do not count. If a name is in both options, the scrubber filters it. The rules for the values still apply to an allowed key.

## Values that the scrubber filters

These rules apply to each text of the event, also to the log messages, the source lines and the local variables.

- Card numbers: 13 to 19 digits with a correct check digit. A number that starts with 0, 1 or 20 is not a card number. In the user, the number must also have the first digits and the length of a card brand.
- Email addresses. In the user, in the headers and in the fields of a request body, an email address stays. But the scrubber filters it in `Referer`, in `Origin` and in a body that is a text. The names that your app gives also keep it, for example `logger` and `server_name`.
- `Bearer` tokens, `Basic` credentials, JSON Web Tokens, Mothtrap keys, and bcrypt and Argon2 hashes.
- The login in a URL. All the text between `://` and the last `@` of `https://user:password@host` becomes `[Filtered]`.
- The login in `user:password@db.example.com` and in `admin:password@proxy:8080`. In the user, the name before the password stays. The text `queue:emails@redis` stays.
- The secret in a webhook URL of Slack, Discord, Telegram, Zapier, Make, Microsoft Teams or Google Chat. This also applies in JSON text and when the URL is percent-encoded.
- The keys of Stripe, OpenAI, Anthropic, GitHub, AWS, Slack, Google and GitLab, and private keys in PEM form, also with no END line.
- The value after a sensitive key: `key=value`, `"key": "value"`, `<password>x</password>`, `--password=x` and `--password x`. The rule also applies in the value of another key, for example `url='https://host/?api_key=value'`.
- The value in `password: value1`, when it looks like a secret. So `Invalid password: too short` stays.
- The value of a placeholder with a sensitive name, for example `{password}`.
- The sensitive keys of a text that is JSON, also when the JSON is cut or is in a JSON string.
- A secret in a percent-encoded text, for example `next=https%3A%2F%2Fh.test%2F%3Ftoken%3DTOKEN`.

In a source line, the scrubber filters the known tokens, the login in a URL, `name=value` with no space around the `=`, and a text in quotes after `=`, for example `password = "x"`.

If a rule fails, the text becomes `[Filtered]`, and the event still goes out.

## The body of a request

The rules read JSON text, the fields of a form and the elements of XML. In another text body, for example CSV text, a secret can have a form that no rule reads. If such a body has a word such as `password`, the full body becomes `[Filtered]`. The scrubber also looks for the word in the part of the body that does not go out.

## The limit for one event

Your app waits while the rules read an event, so the rules read a limited number of characters:

| Part | Limit |
|---|---|
| The data that your app gives | 200,000 characters |
| The body of the request | 50,000 characters more |
| The other data of the request, for example the headers | 30,000 characters more |

Some characters need more work, so each one counts more than one time: `@`, `:`, `=`, `%`, `\`, quotes, brackets, long groups of digits, and names such as `token`. A text that does not fit becomes `[Truncated]`. The message, the exceptions and the tags come first. The contexts, `extra`, the breadcrumbs and the local variables come next. In this group, a small value comes before a large one, so one large value does not remove the id of an order. The request has its own limits, so a client cannot use the limit of your app.

A usual event is far below the limits. The rules also stop after 0.5 seconds of processor time.

## What the scrubber does not find

- A secret with no known form, for example `the password is x`.
- A login with no scheme and no port before a host with no dot, for example `admin:x@proxy`.
- A token of less than 32 characters in a URL path.
- A value in a table that is not a request body, for example in CSV text or in the `value` of an HTML field.

Remove these values in `before_send`.

The Mothtrap server applies its own rules to each event.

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

| Rule | Words |
|---|---|
| The key contains the word | `password`, `token`, `secret`, `session`, `cookie`, `signature`, `jwt`, `bearer`, `sessid`, `credential`, `cvc`, `passcode`, `access_code` and more |
| The word is a whole part of the key, for example `otp_code` | `sig`, `otp`, `pin`, `sid` |
| The key contains the word, but not in a usual name such as `className` or `goodsNumber` | `ssn`, `dsn` |
| The word is the last part of the key | `pass` |
| The word is the whole key or its last part, for example `user[code]` | `code`, `key` |

Usual keys stay, for example `author`, `className`, `possession`, `secretary`, `token_count`, `session_minutes`, `status_code`, `error.code` and `sort[key]`. The file [`tests/keys.json`](../tests/keys.json) has more examples.

`scrub_fields` adds words. `scrub_allow` keeps the exact name of a key, and upper case, `-` and `_` do not count. If a name is in both options, the scrubber filters it. The rules for the values still apply to an allowed key.

## Values that the scrubber filters

These rules apply to each text of the event, also to the log messages, the source lines and the local variables.

- Email addresses and card numbers. In the user that you give, email addresses stay. A number that starts with 0, 1 or 20 is not a card number.
- `Bearer` tokens, JSON Web Tokens, Mothtrap keys, and bcrypt and Argon2 hashes.
- The user info of a URL: all the text before the last `@` of `https://user:password@host`. With no scheme, a host must follow the `@`, for example in `admin:PASSWORD@proxy:8080`. The text `queue:emails@redis` stays.
- The secret in the webhook URL of a Microsoft Teams workflow (`sig`) or of Google Chat (`key` and `token`). This also applies in JSON text with `\u0026` in place of `&`, and when the URL is percent-encoded.
- A secret in a percent-encoded text, for example `next=https%3A%2F%2Fh.test%2F%3Ftoken%3DTOKEN`. Then no part of this text goes out.
- The keys of Stripe, OpenAI, Anthropic, GitHub, AWS, Slack, Google and GitLab.
- The value after a sensitive key: `key=value` and `"key": "value"`. The rule also applies in the value of another key, for example `url='https://host/?api_key=value'`.
- The value in `password: value1`, when it has 6 or more characters with a letter and a digit.
- The value of a placeholder with a sensitive name, for example `{password}`.

The scrubber reads JSON in JSON to 4 levels. A deeper JSON text becomes `[Filtered]`.

A secret with no known form stays in the text. Remove it in `before_send`.

The Mothtrap server applies its own rules to each event.

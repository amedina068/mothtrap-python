# Privacy

[Privacy defaults](../README.md#privacy-defaults) has the short list. This page has the rules of the scrubber.

## The user

- `email`, the names and the IP address need `send_user_email`, `send_user_name` and `send_user_ip`. This also applies to a field such as `first_name` or `last_login_ip`, and to these names in `user.data`.
- A phone number, an address and a birth date become `[Filtered]`, unless `scrub_allow` has the key.
- Another field, for example `plan`, goes out in `user.data`.

## The request

- `Authorization`, `Cookie`, `Set-Cookie` and `Proxy-Authorization` go out only if you add them to `request_headers`.
- `X-Forwarded-For` goes out only with `send_user_ip`, or with its name in `request_headers`.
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

- Email addresses and card numbers. A number that starts with 0, 1 or 20 is not a card number.
- `Bearer` tokens, JSON Web Tokens, Mothtrap keys, and bcrypt and Argon2 hashes.
- The password in `scheme://user:password@host`.
- The keys of Stripe, OpenAI, Anthropic, GitHub, AWS, Slack, Google and GitLab.
- The value after a sensitive key: `key=value` and `"key": "value"`. The rule also applies in the value of another key, for example `url='https://host/?api_key=value'`.
- The value in `password: value1`, when it has 6 or more characters with a letter and a digit.
- The value of a placeholder with a sensitive name, for example `{password}`.

The scrubber reads JSON in JSON to 4 levels. A deeper JSON text becomes `[Filtered]`.

A secret with no known form stays in the text. Remove it in `before_send`.

The Mothtrap server applies its own rules to each event.

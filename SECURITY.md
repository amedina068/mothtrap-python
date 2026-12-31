# Security policy

Only the latest release gets security fixes. If you use an older version, update first.

## Report a security problem

Do not open a public issue, a discussion or a pull request for a security problem. A public report shows the problem to attackers before a fix exists.

1. Open the [private report form](https://github.com/amedina068/mothtrap/security/advisories/new) of the main Mothtrap repo. It is also for the SDKs.
2. Write `mothtrap-python` in the title.
3. Put these items in the report:
   - The version of the SDK and of Python.
   - The framework, if the problem is in an integration.
   - The steps that show the problem.
   - The effect: what an attacker can read, change or send.
   - A fix, if you have one.

Do not put real events, real stack traces or real keys in the report. Use `example.com` and fake values.

## What happens next

One person maintains this project, so answers are not immediate. The maintainer replies in the advisory, prepares a fix in private and publishes a release. Then the advisory becomes public. It gives you credit, unless you ask to stay anonymous.

## How the SDK protects data

- The key goes only into the `Authorization` header, never into the URL or a log line. The SDK needs `https://` for a public host, and it never follows a redirect.
- The `repr()` of the options and of the client does not show the key.
- By default, the SDK sends no cookies, no `Authorization` header, no request body and no local variables. It sends only the id and the IP address of the user that it finds.
- The scrubber removes secrets before the event leaves the app. See [Privacy](docs/privacy.md).
- The SDK has no dependencies.

# Security policy

## Supported versions

Only the latest release gets security fixes. If you use an older version, update to the latest release first.

## Report a security problem

Do not open a public issue, a discussion or a pull request for a security problem. A public report shows the problem to attackers before a fix exists.

Report the problem in private through a GitHub security advisory:

1. Open the **Security** tab of this repository.
2. Click **Report a vulnerability**.
3. Fill in the form and submit it.

Only the maintainer can read the report. Put these items in the report:

- The version of the SDK and of Python that you tested.
- The framework, if the problem is in an integration: Django, Flask, FastAPI, Starlette, or a WSGI or ASGI server.
- The steps that show the problem.
- The effect: what an attacker can read, change or send.
- A fix or a mitigation, if you have one.

Do not put real events, real stack traces or real keys in the report. Use `example.com` and fake values.

## What happens next

One person maintains this project, so answers are not immediate. The maintainer reads each report and replies in the advisory. If the report is correct, the maintainer prepares a fix in the private advisory and publishes a release. Then the advisory becomes public. The advisory gives you credit, unless you ask to stay anonymous.

## What the SDK does to keep data safe

- The SDK sends the key only in the `Authorization` header, never in the URL. It needs `https://` for a public host. It never follows a redirect.
- The `repr()` of the options and of the client does not show the key.
- By default, the SDK sends no cookies, no auth headers, no request body, no local variables, and only the id of the user.
- The scrubber removes secrets before the event leaves the app. README.md, "Privacy defaults", lists the rules.
- The SDK has no runtime dependencies.

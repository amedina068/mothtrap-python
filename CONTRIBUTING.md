# Contributing

This repo holds the Python SDK of Mothtrap. The protocol, the reference server and the contract suite are in [`amedina068/mothtrap-protocol`](https://github.com/amedina068/mothtrap-protocol). The other SDKs are in their own repos:

- [`amedina068/mothtrap-php`](https://github.com/amedina068/mothtrap-php)
- [`amedina068/mothtrap-js`](https://github.com/amedina068/mothtrap-js)

Send an issue about this SDK to this repo. Send an issue about the protocol, the schema or a scenario to mothtrap-protocol.

## Before you start

- Read [`protocol/PROTOCOL.md`](https://github.com/amedina068/mothtrap-protocol/blob/main/protocol/PROTOCOL.md). The SDK sends what it describes.
- The SDK never throws into the app. Each public function catches its own errors and logs them one time.
- The SDK sends no personal data by default, except `user.id`.
- The package has no runtime dependencies. An integration imports its framework only inside its own module.

## Setup

You need Python 3.10 or later, [uv](https://docs.astral.sh/uv/), Node 22.12 or later, and git.

```sh
git clone https://github.com/amedina068/mothtrap-python.git
cd mothtrap-python
uv sync
scripts/fetch-protocol.sh
```

## Checks

Run these checks before you open a pull request. CI runs the same checks.

| Check | Command |
|---|---|
| Tests with coverage | `uv run pytest --cov` |
| Format | `uv run ruff format --check .` |
| Lint | `uv run ruff check .` |
| Types (mypy strict) | `uv run mypy` |
| Version and CHANGELOG | `uv run python scripts/check_version.py` |
| Pinned actions | `scripts/check-action-pins.sh` |
| Contract suite | `node .mothtrap-protocol/contract/runner/run.mjs --root .` |

To run the tests on another Python version, give it to uv, for example `uv run -p 3.10 pytest`.

## Pull requests

- Keep a pull request small: one slice, one fix or one feature.
- Add tests for each change. Coverage must stay at 85 percent or more.
- Add an entry to the `Unreleased` section of `CHANGELOG.md` for each change that a user can see.
- Write the docs in plain English: short sentences, active voice, one instruction for each step.
- Use conventional commits, for example `fix(transport): read Retry-After as an HTTP date`.
- Pin each GitHub Action to a full commit SHA, with the version in a comment.
- CI must be green before a merge.

## Security

Do not open a public issue for a security problem. [SECURITY.md](SECURITY.md) gives the steps for a private report.

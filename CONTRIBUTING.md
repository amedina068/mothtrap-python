# Contributing

Send an issue about this SDK to this repo. Send an issue about the protocol to [mothtrap-protocol](https://github.com/amedina068/mothtrap-protocol).

Do not open a public issue for a security problem. [SECURITY.md](SECURITY.md) has the steps for a private report.

## Setup

You need Python 3.10 or later, [uv](https://docs.astral.sh/uv/), Node 22.12 or later, and git.

```sh
git clone https://github.com/amedina068/mothtrap-python.git
cd mothtrap-python
uv sync
scripts/fetch-protocol.sh
```

`scripts/fetch-protocol.sh` clones the mothtrap-protocol tag of `.protocol-ref` into `.mothtrap-protocol/`. The tests use its JSON Schema, and the contract suite uses its reference server.

## Checks

CI runs these checks. Run them before you open a pull request:

| Check | Command |
|---|---|
| Tests with coverage | `uv run pytest --cov` |
| Format | `uv run ruff format --check .` |
| Lint | `uv run ruff check .` |
| Types | `uv run mypy` |
| Version and changelog | `uv run python scripts/check_version.py` |
| Build | `uv build && uv run twine check --strict dist/*` |
| Pinned actions | `scripts/check-action-pins.sh` |
| Contract suite | `node .mothtrap-protocol/contract/runner/run.mjs --root .` |

To test with another Python version, use for example `uv run -p 3.10 pytest`.

## Rules of the SDK

- The SDK obeys [`PROTOCOL.md`](https://github.com/amedina068/mothtrap-protocol/blob/main/protocol/PROTOCOL.md).
- It never throws into the app. Each public function catches its own errors and logs them one time.
- It sends no personal data by default, except `user.id`.
- It has no runtime dependencies. An integration imports its framework only inside its own module.

## Pull requests

- Make one fix or one feature in each pull request.
- Add tests for each change. The coverage must stay at 85 percent or more.
- Add an entry to the `Unreleased` section of `CHANGELOG.md` for each change that a user can see.
- Write the docs with short sentences and active voice.
- Use conventional commits, for example `fix(transport): read Retry-After as an HTTP date`.
- Pin each GitHub Action to a full commit SHA, with the version in a comment.

[docs/RELEASING.md](docs/RELEASING.md) has the release steps.

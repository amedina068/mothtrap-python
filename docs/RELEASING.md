# Releasing mothtrap-python

`release.yml` publishes the package `mothtrap` to PyPI from a tag `vX.Y.Z` on `main`. Nothing is on PyPI yet. On 2026-12-21, the name `mothtrap` was free on PyPI and on TestPyPI. The owner must do the one-time setup first. Until then, a tag runs the checks, builds the packages and publishes nothing.

## One-time setup (the owner)

1. Sign in to [pypi.org](https://pypi.org) with the account that will own the project. Turn on two-factor authentication.
2. Add a pending trusted publisher. Open "Your account", then "Publishing", then "Add a new pending publisher", then "GitHub":
   - PyPI project name: `mothtrap`.
   - Owner: `amedina068`.
   - Repository name: `mothtrap-python`.
   - Workflow name: `release.yml`.
   - Environment name: `pypi`.

   A pending publisher does not reserve the name. The first publish makes the project and turns the pending publisher into a normal trusted publisher. If another account takes the name before the first publish, the publish fails.
3. In the GitHub repo settings, open "Environments" and create the environment `pypi`:
   - Add the owner as a required reviewer.
   - Under "Deployment branches and tags", allow only tags that match `v*`.
4. In the GitHub repo settings, open "Secrets and variables", then "Actions", then "Variables". Add the repository variable `PYPI_PUBLISH_READY` with the value `true`.
5. Optional: add a tag ruleset in the GitHub repo settings. Let only the owner create, change or delete tags that match `v*`.

The repo has no PyPI token. The publish job gets a short-lived token through OIDC. The publish action uploads a PEP 740 attestation for each file.

## Versions and tags

- The version is in `src/mothtrap/_version.py`. `pyproject.toml` reads it from there.
- The tag is `vX.Y.Z`, for example `v0.1.0`. A version with a suffix, for example `v0.2.0-beta.1`, is a pre-release. PyPI shows it as `0.2.0b1`, and `pip install mothtrap` does not install it.
- `1.0.0` comes after two owner apps ran the SDK in production for two weeks, as for the other SDKs.

## Make a release

1. Make sure that `main` is green: CI and Contract.
2. In a pull request, change the version in `src/mothtrap/_version.py`.
3. In the same pull request, move the `Unreleased` entries of `CHANGELOG.md` to a new section `## [x.y.z] - YYYY-MM-DD`. Keep an empty `## [Unreleased]` section above it.
4. Run `uv run python scripts/check_version.py x.y.z`.
5. Merge the pull request.
6. Tag the merge commit on `main` and push the tag:

   ```sh
   git tag v0.1.0
   git push origin v0.1.0
   ```

7. `release.yml` runs these jobs:
   1. `version` validates the tag name, makes sure that the tag is on `main`, and makes sure that the code and the CHANGELOG have the version of the tag.
   2. `ci` and `contract` run all the checks, the tests on Python 3.10 to 3.14 and the contract suite.
   3. `build` builds the sdist and the wheel with no cache, runs `twine check`, and uploads the files. It has read permission only.
   4. `publish` waits for the approval of the `pypi` environment. Then it downloads the files and publishes them with trusted publishing. It runs only when `PYPI_PUBLISH_READY` is `true`.
8. Make a GitHub release for the tag. Copy the CHANGELOG section into it.
9. Install the new version in a clean environment and import it:

   ```sh
   uv run --no-project --with mothtrap==0.1.0 python -c "import mothtrap; print(mothtrap.__version__)"
   ```

## The protocol tag

`.protocol-ref` pins a tag of [mothtrap-protocol](https://github.com/amedina068/mothtrap-protocol). To use a new protocol tag, change `.protocol-ref` in a pull request. CI then runs the tests and the contract suite against the new tag.

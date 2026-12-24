# Releasing mothtrap-python

`release.yml` publishes the package `mothtrap` to PyPI from a tag `vX.Y.Z` on `main`.

CAUTION: The publish starts when the checks are green. The `pypi` environment waits for no approval, and it accepts each branch and tag. Push a tag only when you want the release.

## Make a release

1. Make sure that CI and Contract are green on `main`.
2. In a pull request, change the version in `src/mothtrap/_version.py`.
3. In the same pull request, move the `Unreleased` entries of `CHANGELOG.md` to a new section `## [x.y.z] - YYYY-MM-DD`. Keep an empty `## [Unreleased]` section above it.
4. If the release starts a new `0.x` line, update the support table of `README.md`.
5. Run `uv run python scripts/check_version.py x.y.z`.
6. Merge the pull request.
7. Tag the merge commit on `main` and push the tag:

   ```sh
   git tag vX.Y.Z
   git push origin vX.Y.Z
   ```

8. Make sure that `release.yml` is green. Its jobs run in this order:
   1. `version` checks the tag, the code and the changelog.
   2. `ci` and `contract` run all the checks and tests.
   3. `build` builds the sdist and the wheel, and runs `twine check`.
   4. `publish` sends the files to PyPI. It runs only when the repository variable `PYPI_PUBLISH_READY` is `true`.
9. Make a GitHub release for the tag. Copy the section of the changelog into it.
10. Install the new version in a clean environment:

    ```sh
    uv run --no-project --with mothtrap==X.Y.Z python -c "import mothtrap; print(mothtrap.__version__)"
    ```

A version with a suffix, for example `v0.5.0-beta.1`, is a pre-release. PyPI shows it as `0.5.0b1`, and `pip install mothtrap` does not install it.

## The protocol tag

`.protocol-ref` has the tag of [mothtrap-protocol](https://github.com/amedina068/mothtrap-protocol) that the tests use. To use a new tag, change this file in a pull request.

## The PyPI setup

This setup is complete. The repo has no PyPI token: the publish job gets a short-lived token through OIDC. To repair the setup, use these values:

- Trusted publisher on PyPI: project `mothtrap`, owner `amedina068`, repository `mothtrap-python`, workflow `release.yml`, environment `pypi`.
- Repository variable `PYPI_PUBLISH_READY`: `true`. With another value, a tag runs the checks and publishes nothing.

These protections are possible in the GitHub repo settings, and they are off today:

- A required reviewer for the environment `pypi`.
- A rule that lets only `v*` tags use the environment `pypi`.
- A tag ruleset that lets only the owner push `v*` tags.

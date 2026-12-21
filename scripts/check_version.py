"""Makes sure that the version of the code and the CHANGELOG match.

    python scripts/check_version.py          # CI: the version is valid
    python scripts/check_version.py 0.1.0    # release: the tag is the version

With no argument, the script checks that src/mothtrap/_version.py has a
valid version and that CHANGELOG.md has an Unreleased section. With a
version, it also checks that the code has that version and that
CHANGELOG.md has a section for it.
"""

from __future__ import annotations

import re
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
SEMVER = re.compile(r"^[0-9]+\.[0-9]+\.[0-9]+(-[0-9A-Za-z.]+)?$")


def main(argv: list[str]) -> int:
    source = (ROOT / "src" / "mothtrap" / "_version.py").read_text(encoding="utf-8")
    match = re.search(r'^VERSION = "([^"]+)"$', source, re.MULTILINE)
    if match is None:
        print("src/mothtrap/_version.py has no VERSION line.", file=sys.stderr)
        return 1
    version = match.group(1)
    if not SEMVER.match(version):
        print(f"The version {version} is not X.Y.Z or X.Y.Z-suffix.", file=sys.stderr)
        return 1
    changelog = (ROOT / "CHANGELOG.md").read_text(encoding="utf-8")
    if "## [Unreleased]" not in changelog:
        print("CHANGELOG.md has no section ## [Unreleased].", file=sys.stderr)
        return 1
    if len(argv) > 1:
        wanted = argv[1].removeprefix("v")
        if wanted != version:
            print(f"The tag has the version {wanted}, but the code has {version}.", file=sys.stderr)
            return 1
        heading = rf"^## \[{re.escape(version)}\] - \d{{4}}-\d{{2}}-\d{{2}}$"
        if not re.search(heading, changelog, re.MULTILINE):
            print(f"CHANGELOG.md has no section ## [{version}] - YYYY-MM-DD.", file=sys.stderr)
            return 1
    print(f"The version is {version}.")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))

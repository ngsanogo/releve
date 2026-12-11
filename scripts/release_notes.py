#!/usr/bin/env python3
"""Print the CHANGELOG.md section a release tag publishes as its notes.

    scripts/release_notes.py v0.4.0          # the "## [0.4.0] - …" section
    scripts/release_notes.py v0.4.0-rc.1     # a pre-release: "## [Unreleased]"

A pre-release leaves the changelog on the last final release (see
tests/test_integration_packaging.py), so its notes are what is unreleased.
Exits 1 when the section is missing or empty: the release workflow runs this
before anything is published.
"""

from __future__ import annotations

import re
import sys
from pathlib import Path

CHANGELOG = Path(__file__).resolve().parents[1] / "CHANGELOG.md"
_TAG = re.compile(r"v?(?P<version>\d+\.\d+\.\d+)(?P<pre>-[0-9A-Za-z.]+)?")


def heading_for(tag: str) -> str:
    """The changelog heading a tag's notes live under."""
    match = _TAG.fullmatch(tag.strip())
    if match is None:
        raise ValueError(f"{tag!r} is not a release tag (vX.Y.Z or vX.Y.Z-rc.N)")
    return "Unreleased" if match["pre"] else match["version"]


def notes(changelog: str, tag: str) -> str:
    """The body of the tag's section, without its heading."""
    heading = heading_for(tag)
    pattern = rf"^## \[{re.escape(heading)}\][^\n]*\n(.*?)(?=^## |\Z)"
    match = re.search(pattern, changelog, flags=re.MULTILINE | re.DOTALL)
    if match is None:
        raise LookupError(f"CHANGELOG.md has no '## [{heading}]' section")
    body = match.group(1).strip()
    if not body:
        raise LookupError(f"CHANGELOG.md's '## [{heading}]' section is empty")
    return body + "\n"


def main(argv: list[str]) -> int:
    if len(argv) != 1:
        print(f"usage: {Path(__file__).name} vX.Y.Z[-rc.N]", file=sys.stderr)
        return 2
    try:
        sys.stdout.write(notes(CHANGELOG.read_text(encoding="utf-8"), argv[0]))
    except (ValueError, LookupError) as error:
        print(error, file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))

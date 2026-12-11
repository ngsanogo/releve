#!/usr/bin/env python3
"""Refuse production dependencies whose license is not on the allow-list.

Reads METADATA from the environment that `uv sync --frozen` built. Only the
locked production set is checked: pass the output of

    uv export --frozen --no-dev --no-emit-project --no-hashes

on stdin, one ``name==version`` per line (environment markers allowed).

Exit 1 with one line per problem. Dual-license expressions are accepted when
every identifier of at least one ``OR`` branch is allowed (the elected side).
"""

from __future__ import annotations

import importlib.metadata
import re
import sys
from collections.abc import Iterable

# OSI-approved SPDX identifiers this project redistributes under MIT.
ALLOWED: frozenset[str] = frozenset(
    {
        "0BSD",
        "Apache-2.0",
        "BSD",
        "BSD License",  # setuptools classifier wording
        "BSD-2-Clause",
        "BSD-3-Clause",
        "ISC",
        "MIT",
        "MIT License",
        "MIT-0",
        "PSF-2.0",
        "Python-2.0",
        "Unlicense",
        "Zlib",
    }
)

# Named packages taken under an expression outside ALLOWED, for a stated reason.
# The expression must match METADATA exactly.
EXCEPTIONS: dict[str, str] = {
    # Eclipse Distribution License 1.0 is BSD-3-Clause; EPL is the other option.
    "paho-mqtt": "EPL-2.0 OR BSD-3-Clause",
}

_REQ = re.compile(r"^([A-Za-z0-9][A-Za-z0-9._-]*)==")


def allowed(expression: str) -> bool:
    """Whether a SPDX expression may ship with releve."""
    text = expression.strip()
    if text.startswith("(") and text.endswith(")"):
        text = text[1:-1]
    return any(
        all(part.strip() in ALLOWED for part in choice.split(" AND "))
        for choice in text.split(" OR ")
    )


def packages_from_export(lines: Iterable[str]) -> list[tuple[str, bool]]:
    """``(name, has_environment_marker)`` from ``uv export`` lines."""
    names: list[tuple[str, bool]] = []
    for raw in lines:
        line = raw.strip()
        if not line or line.startswith(("#", "-")):
            continue
        marker = ";" in line
        line = line.split(";", 1)[0].strip()
        match = _REQ.match(line)
        if match:
            names.append((match.group(1), marker))
    return names


def license_of(name: str) -> str:
    """Best-effort SPDX (or classifier) string from installed METADATA."""
    dist = importlib.metadata.distribution(name)
    meta = dist.metadata
    expr = meta.get("License-Expression")
    if expr:
        return expr.strip()
    license_field = (meta.get("License") or "").strip()
    if license_field and "\n" not in license_field and len(license_field) < 80:
        return license_field
    for classifier in meta.get_all("Classifier") or []:
        if classifier.startswith("License ::") and "OSI Approved" in classifier:
            return str(classifier).rsplit("::", 1)[-1].strip()
    return "Unknown"


def _canonical(name: str) -> str:
    return name.lower().replace("_", "-")


def refusals(entries: Iterable[tuple[str, bool]]) -> list[str]:
    problems: list[str] = []
    seen: set[str] = set()
    for name, has_marker in entries:
        key = _canonical(name)
        if key in seen:
            continue
        seen.add(key)
        try:
            expression = license_of(name)
        except importlib.metadata.PackageNotFoundError:
            try:
                expression = license_of(name.replace("-", "_"))
            except importlib.metadata.PackageNotFoundError:
                if has_marker:
                    # Optional wheel for another platform (e.g. emscripten).
                    continue
                problems.append(f"{name}: not installed (run uv sync --frozen)")
                continue
        excepted = False
        for exception_name, value in EXCEPTIONS.items():
            if _canonical(exception_name) == key and value == expression:
                excepted = True
                break
        if excepted:
            continue
        if allowed(expression):
            continue
        if expression == "Unknown":
            problems.append(f"{name}: states no license")
        else:
            problems.append(f"{name}: {expression} is not a license the project takes")
    return problems


def main(argv: list[str] | None = None) -> int:
    del argv  # stdin only
    entries = packages_from_export(sys.stdin)
    if not entries:
        print(
            "no packages on stdin: pipe `uv export --frozen --no-dev --no-emit-project`",
            file=sys.stderr,
        )
        return 1
    problems = refusals(entries)
    for problem in problems:
        print(problem, file=sys.stderr)
    if problems:
        print(
            "\nA production dependency's license must be OSI-permissive "
            "(see CONTRIBUTING.md). scripts/check_licenses.py has the list.",
            file=sys.stderr,
        )
        return 1
    print(f"✔ {len(entries)} production packages: licenses allowed")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

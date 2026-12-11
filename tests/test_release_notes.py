"""The release notes the release workflow takes from CHANGELOG.md."""

from __future__ import annotations

import importlib.util
import re
import types
from pathlib import Path

import pytest

import releve

ROOT = Path(__file__).resolve().parents[1]

CHANGELOG = """# Changelog

## [Unreleased]

### Added
- Something new.

## [0.4.0] - 2026-12-01

### Fixed
- A bug.

## [0.3.0] - 2026-11-01

### Added
- The first thing.
"""


def _release_notes() -> types.ModuleType:
    spec = importlib.util.spec_from_file_location(
        "release_notes", ROOT / "scripts" / "release_notes.py"
    )
    assert spec is not None
    assert spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_a_final_release_publishes_its_own_section() -> None:
    assert _release_notes().notes(CHANGELOG, "v0.4.0") == "### Fixed\n- A bug.\n"


def test_the_last_section_ends_at_the_end_of_the_file() -> None:
    assert _release_notes().notes(CHANGELOG, "v0.3.0") == "### Added\n- The first thing.\n"


def test_a_pre_release_publishes_what_is_unreleased() -> None:
    assert _release_notes().notes(CHANGELOG, "v0.5.0-rc.1") == "### Added\n- Something new.\n"


@pytest.mark.parametrize("tag", ["v0.9.0", "v0.4"])
def test_a_tag_without_its_section_stops_the_release(tag: str) -> None:
    with pytest.raises((LookupError, ValueError)):
        _release_notes().notes(CHANGELOG, tag)


def test_an_empty_section_stops_the_release() -> None:
    with pytest.raises(LookupError, match="empty"):
        _release_notes().notes("## [Unreleased]\n\n## [0.1.0] - 2026-01-01\n- x\n", "v0.2.0-rc.1")


def test_the_current_version_has_notes() -> None:
    """What a tag of this checkout would publish exists, so the tag will not fail late."""
    final = re.fullmatch(r"\d+\.\d+\.\d+", releve.__version__)
    tag = f"v{releve.__version__}" if final else "v0.0.0-rc.0"
    assert _release_notes().notes((ROOT / "CHANGELOG.md").read_text(encoding="utf-8"), tag)


def test_main_reports_on_stderr(capsys: pytest.CaptureFixture[str]) -> None:
    module = _release_notes()
    assert module.main(["v0.0.1"]) == 1
    assert "no '## [0.0.1]' section" in capsys.readouterr().err
    assert module.main([]) == 2

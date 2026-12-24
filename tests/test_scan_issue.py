"""The script that keeps one issue open while the daily scan of the published image fails."""

from __future__ import annotations

import json
import shutil
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / "scripts" / "scan-issue.sh"
TITLE = "The daily scan of the published image fails"
RUN = "https://github.test/owner/releve/actions/runs/1"

pytestmark = pytest.mark.skipif(shutil.which("jq") is None, reason="needs jq")

# A `gh` that lists the issues of $ISSUES and records every other call in $CALLS.
FAKE_GH = """#!/bin/sh
if [ "$1 $2" = "issue list" ]; then
  cat "$ISSUES"
else
  printf '%s\\n' "$*" >> "$CALLS"
fi
"""


def scan_issue(
    tmp_path: Path, action: str, open_issues: list[dict[str, object]]
) -> tuple[subprocess.CompletedProcess[str], str]:
    """Run the script against a fake `gh`; returns its result and the calls that change issues."""
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    gh = bin_dir / "gh"
    gh.write_text(FAKE_GH, encoding="utf-8")
    gh.chmod(0o755)
    issues, calls = tmp_path / "issues.json", tmp_path / "calls"
    issues.write_text(json.dumps(open_issues), encoding="utf-8")
    calls.touch()
    environment = {
        "PATH": f"{bin_dir}:/usr/bin:/bin:{Path(shutil.which('jq') or '').parent}",
        "GITHUB_REPOSITORY": "owner/releve",
        "ISSUES": str(issues),
        "CALLS": str(calls),
    }
    result = subprocess.run(
        ["/bin/bash", str(SCRIPT), action, TITLE, RUN],
        check=False,
        capture_output=True,
        text=True,
        env=environment,
    )
    return result, calls.read_text(encoding="utf-8")


def test_a_failing_scan_opens_one_issue_that_names_the_run(tmp_path: Path) -> None:
    result, calls = scan_issue(tmp_path, "open", [{"number": 7, "title": f"{TITLE} again"}])

    assert result.returncode == 0, result.stderr
    assert calls.startswith(f"issue create --repo owner/releve --title {TITLE} --body ")
    assert RUN in calls
    assert "ghcr.io/owner/releve:latest" in calls


def test_a_scan_that_keeps_failing_opens_no_second_issue(tmp_path: Path) -> None:
    result, calls = scan_issue(tmp_path, "open", [{"number": 7, "title": TITLE}])

    assert result.returncode == 0, result.stderr
    assert calls == ""
    assert "#7 is already open" in result.stdout


def test_the_first_scan_that_passes_again_closes_the_issue(tmp_path: Path) -> None:
    open_issues = [{"number": 3, "title": "Something else"}, {"number": 7, "title": TITLE}]

    result, calls = scan_issue(tmp_path, "close", open_issues)

    assert result.returncode == 0, result.stderr
    assert calls == f"issue close 7 --repo owner/releve --comment The scan passes again: {RUN}\n"


def test_a_passing_scan_with_no_issue_open_changes_nothing(tmp_path: Path) -> None:
    result, calls = scan_issue(tmp_path, "close", [{"number": 3, "title": "Something else"}])

    assert result.returncode == 0, result.stderr
    assert calls == ""


def test_an_unknown_action_is_refused(tmp_path: Path) -> None:
    result, calls = scan_issue(tmp_path, "reopen", [])

    assert result.returncode == 2
    assert calls == ""

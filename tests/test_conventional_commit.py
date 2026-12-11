"""The Conventional Commits script used by the hook and by CI."""

from __future__ import annotations

import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / "scripts" / "validate-conventional-commit.sh"


def _check(message: str, tmp_path: Path) -> subprocess.CompletedProcess[str]:
    path = tmp_path / "COMMIT_EDITMSG"
    path.write_text(message, encoding="utf-8")
    return subprocess.run(
        ["/bin/sh", str(SCRIPT), str(path)],
        check=False,
        capture_output=True,
        text=True,
    )


@pytest.mark.parametrize(
    "message",
    [
        "feat: add a thing\n",
        "fix(store): keep richer upserts\n",
        "chore(deps)!: drop an old pin\n\nBREAKING CHANGE: gone.\n",
        "Merge branch 'main' into feat/x\n",
        'Revert "feat: add a thing"\n',
    ],
)
def test_accepted_messages(message: str, tmp_path: Path) -> None:
    result = _check(message, tmp_path)
    assert result.returncode == 0, result.stderr


@pytest.mark.parametrize(
    "message",
    [
        "Added a thing\n",
        "feat: trailing period.\n",
        "feat: " + ("x" * 100) + "\n",
        "feat: ok\n\n" + ("body " * 30) + "\n",
        "feat: ok\n\nCo-authored-by: A Tool <tool@example.com>\n",
        "feat: ok\n\nco-authored-by: Someone <someone@example.com>\n",
    ],
)
def test_refused_messages(message: str, tmp_path: Path) -> None:
    result = _check(message, tmp_path)
    assert result.returncode == 1, result.stdout + result.stderr

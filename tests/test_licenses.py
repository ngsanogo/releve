"""The license allow-list (`make licenses`, CI's audit job) and what NOTICE names."""

from __future__ import annotations

import importlib.util
import re
import tomllib
import types
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]


def _check_licenses() -> types.ModuleType:
    path = ROOT / "scripts" / "check_licenses.py"
    spec = importlib.util.spec_from_file_location("check_licenses", path)
    assert spec is not None
    assert spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_allowed_expressions() -> None:
    check_licenses = _check_licenses()
    assert check_licenses.allowed("MIT")
    assert check_licenses.allowed("BSD License")
    assert check_licenses.allowed("EPL-2.0 OR BSD-3-Clause")
    assert check_licenses.allowed("(MIT OR Apache-2.0)")
    assert not check_licenses.allowed("GPL-3.0-only")
    assert not check_licenses.allowed("MIT AND GPL-3.0-only")
    assert not check_licenses.allowed("Unknown")


def test_export_parser() -> None:
    check_licenses = _check_licenses()
    lines = [
        "# comment",
        "httpx2==2.16.0",
        "jinja2==3.1.6 ; python_full_version >= '3.14'",
        "httpx2-jsfetch==1.0 ; sys_platform == 'emscripten'",
        "",
    ]
    assert check_licenses.packages_from_export(lines) == [
        ("httpx2", False),
        ("jinja2", True),
        ("httpx2-jsfetch", True),
    ]


def test_notice_lists_every_direct_runtime_dependency() -> None:
    data = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))
    direct = []
    for item in data["project"]["dependencies"]:
        name = re.split(r"[<>=\[]", item, maxsplit=1)[0].strip().lower()
        direct.append(name)
    notice = (ROOT / "NOTICE").read_text(encoding="utf-8").lower()
    missing = [name for name in direct if name not in notice]
    assert missing == [], f"NOTICE must name each direct dependency: {missing}"


@pytest.mark.parametrize("path", ["LICENSE", "NOTICE"])
def test_license_files_are_packaged(path: str) -> None:
    data = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))
    assert path in data["project"]["license-files"]

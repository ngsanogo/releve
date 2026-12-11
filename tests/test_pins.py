"""Each version has one source; every copy must match (AGENTS.md)."""

from __future__ import annotations

import re
import tomllib
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


def _mise_min_version() -> str:
    data = tomllib.loads((ROOT / "mise.toml").read_text(encoding="utf-8"))
    return str(data["min_version"])


def _mise_action_versions() -> set[str]:
    versions: set[str] = set()
    for path in (ROOT / ".github" / "workflows").glob("*.yml"):
        lines = path.read_text(encoding="utf-8").splitlines()
        for i, line in enumerate(lines):
            if "jdx/mise-action@" in line:
                follow = "\n".join(lines[i + 1 : i + 4])
                match = re.search(r'version:\s*"([0-9.]+)"', follow)
                assert match, f"{path.name}:{i + 1}: mise-action must name mise's version"
                versions.add(match.group(1))
    return versions


def _mise_tools() -> dict[str, str]:
    data = tomllib.loads((ROOT / "mise.toml").read_text(encoding="utf-8"))
    return {name: str(version) for name, version in data["tools"].items()}


def _dockerfile_uv() -> str:
    text = (ROOT / "Dockerfile").read_text(encoding="utf-8")
    match = re.search(r"ghcr\.io/astral-sh/uv:([0-9.]+)@", text)
    assert match, "Dockerfile must pin ghcr.io/astral-sh/uv:<version>@sha256:…"
    return match.group(1)


def _dockerfile_python() -> str:
    text = (ROOT / "Dockerfile").read_text(encoding="utf-8")
    match = re.search(
        r"^FROM python:([0-9.]+)-slim-\w+@sha256:[0-9a-f]{64} AS ", text, re.MULTILINE
    )
    assert match, "Dockerfile must start a stage FROM python:<version>-slim-…@sha256:…"
    return match.group(1)


def _workflow_uv_versions() -> set[str]:
    versions: set[str] = set()
    for path in (ROOT / ".github" / "workflows").glob("*.yml"):
        lines = path.read_text(encoding="utf-8").splitlines()
        for i, line in enumerate(lines):
            if "astral-sh/setup-uv@" in line:
                for follow in lines[i + 1 : i + 6]:
                    match = re.search(r'version:\s*"([0-9.]+)"', follow)
                    if match:
                        versions.add(match.group(1))
                        break
    return versions


def _pre_commit_gitleaks() -> str:
    text = (ROOT / ".pre-commit-config.yaml").read_text(encoding="utf-8")
    match = re.search(r"repo:\s*https://github\.com/gitleaks/gitleaks\n\s+rev:\s*v([0-9.]+)", text)
    assert match, "pre-commit must pin gitleaks"
    return match.group(1)


def _uv_build_backend() -> str:
    data = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))
    requires = data["build-system"]["requires"]
    for item in requires:
        if isinstance(item, str) and item.startswith("uv_build=="):
            return str(item.split("==", 1)[1])
    raise AssertionError("pyproject.toml must pin uv_build==…")


def _python_version_file() -> str:
    return (ROOT / ".python-version").read_text(encoding="utf-8").strip()


def _mqtt_images() -> set[str]:
    makefile = (ROOT / "Makefile").read_text(encoding="utf-8")
    ci = (ROOT / ".github" / "workflows" / "ci.yml").read_text(encoding="utf-8")
    make_match = re.search(r"MQTT_IMAGE\s*:=\s*(\S+)", makefile)
    assert make_match, "Makefile must set MQTT_IMAGE"
    ci_match = re.search(r"docker run[^\n]* (eclipse-mosquitto:\S+)", ci)
    assert ci_match, "ci.yml must start eclipse-mosquitto with the same digest pin"
    return {make_match.group(1), ci_match.group(1)}


def test_uv_pins_agree() -> None:
    tools = _mise_tools()
    assert tools["uv"] == _dockerfile_uv() == _uv_build_backend()
    workflow_versions = _workflow_uv_versions()
    assert workflow_versions == {tools["uv"]}, workflow_versions


def test_mise_action_runs_the_minimum_mise() -> None:
    assert _mise_action_versions() == {_mise_min_version()}


def test_gitleaks_pins_agree() -> None:
    tools = _mise_tools()
    assert tools["gitleaks"] == _pre_commit_gitleaks()


def test_python_image_matches_python_version_file() -> None:
    assert _dockerfile_python() == _python_version_file()


def test_every_base_image_is_one_dependabot_can_update() -> None:
    """Dependabot reads image references on FROM lines, not in ARG defaults: an image
    named through a variable never gets its digest, and Debian's fixes, refreshed."""
    lines = (ROOT / "Dockerfile").read_text(encoding="utf-8").splitlines()
    assert not [line for line in lines if re.match(r"FROM\s+\$", line)]


def test_mqtt_broker_image_is_shared() -> None:
    images = _mqtt_images()
    assert len(images) == 1, images


def test_the_image_names_the_project_s_licence() -> None:
    """The label is a copy of pyproject's `license`: a relicensing must move both."""
    project = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))["project"]
    text = (ROOT / "Dockerfile").read_text(encoding="utf-8")
    labels = re.findall(r'org\.opencontainers\.image\.licenses="([^"]+)"', text)
    assert labels == [project["license"]]

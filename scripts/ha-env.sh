#!/usr/bin/env bash
# Builds the environment the Home Assistant integration is tested in. Shared by
# `make setup`, `make test-ha` and CI so they cannot drift.
#
#   scripts/ha-env.sh .venv-ha
#
# tests_ha/requirements.txt names one Home Assistant (pytest-homeassistant
# carries the core's version). Home Assistant pins the libraries it imports,
# not the ones those import: left to the resolver, they float to versions no
# Home Assistant runs. On 2026-12-24 a fresh environment took habluetooth 10
# under a core that runs 7.2.1, and every test failed in the test package's own
# fixtures, while an environment built two weeks earlier still passed.
#
# Home Assistant ships the versions it runs with, in its wheel:
# homeassistant/package_constraints.txt. The first install brings that file,
# the second holds the whole environment to it. tests_ha/test_environment.py
# fails, and names the packages, when an environment was built without it.
set -euo pipefail

venv="${1:?usage: scripts/ha-env.sh <venv-dir>}"

cd "$(dirname "$0")/.."
uv venv --quiet --allow-existing "$venv"
uv pip install --quiet --python "$venv" --requirements tests_ha/requirements.txt
constraints="$("$venv/bin/python" -c '
import pathlib
import homeassistant
print(pathlib.Path(homeassistant.__file__).with_name("package_constraints.txt"))
')"
uv pip install --quiet --python "$venv" --requirements tests_ha/requirements.txt \
  --constraints "$constraints"

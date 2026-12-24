"""A fake releve API, served through Home Assistant's aiohttp mock."""

from __future__ import annotations

from collections.abc import Callable
from importlib import metadata
from pathlib import Path
from typing import Any

import homeassistant
import pytest
from packaging.requirements import Requirement
from pytest_homeassistant.test_util.aiohttp import AiohttpClientMocker

URL = "http://releve.test:8080"
PDL = "01234567890123"
USAGE_POINTS: list[dict[str, Any]] = [
    {
        "id": PDL,
        "name": "",
        "datasets": ["daily_consumption", "max_power"],
        "last_success": "2026-09-12T10:00:00+00:00",
    }
]
STATE: dict[str, Any] = {
    "energy_yesterday_kwh": 6.125,
    "energy_last_7_days_kwh": None,
    "energy_last_30_days_kwh": None,
    "latest_day": "2026-09-11",
    "max_power_yesterday_va": 6100,
}
GRID: dict[str, Any] = {
    "day": "2026-09-12",
    "tempo_today": "WHITE",
    "ecowatt_today": 2,
    "ecowatt_message": "tendu",
    "tempo_days_left_blue": None,
    "tempo_days_left_white": None,
    "tempo_days_left_red": None,
    "tempo_prices": None,
}

type Serve = Callable[..., None]


def drifted_from_home_assistant() -> list[str]:
    """Installed packages at a version Home Assistant's own constraints refuse.

    Home Assistant pins the libraries it imports, not the ones those import.
    `scripts/ha-env.sh` holds the environment to the constraints Home Assistant
    ships in its wheel; an environment built without them floats.
    """
    constraints = Path(homeassistant.__file__).with_name("package_constraints.txt")
    drifted = []
    for line in constraints.read_text(encoding="utf-8").splitlines():
        text = line.split("#", 1)[0].strip()
        if not text:
            continue
        wanted = Requirement(text)
        if wanted.marker is not None and not wanted.marker.evaluate():
            continue
        try:
            installed = metadata.version(wanted.name)
        except metadata.PackageNotFoundError:
            continue  # a constraint binds only what is installed
        if not wanted.specifier.contains(installed, prereleases=True):
            drifted.append(f"{wanted.name} {installed} (Home Assistant: {wanted.specifier})")
    return drifted


def pytest_sessionstart() -> None:
    """Refuse an environment that is not the Home Assistant these tests name.

    Before the first fixture: on 2026-12-24 a floating habluetooth 10, under a
    core that runs 7.2.1, failed every test inside the test package's fixtures.
    """
    drifted = drifted_from_home_assistant()
    if drifted:
        pytest.exit(
            "this environment is not Home Assistant's (`make test-ha` builds it, with "
            "scripts/ha-env.sh): " + ", ".join(drifted),
            returncode=pytest.ExitCode.USAGE_ERROR,
        )


@pytest.fixture
def hass_config_dir(hass_tmp_config_dir: str) -> str:
    """Each test's Home Assistant writes its files in a temporary directory, not in tests_ha/."""
    return hass_tmp_config_dir


@pytest.fixture(autouse=True)
def auto_enable_custom_integrations(enable_custom_integrations: None) -> None:
    """Let Home Assistant load custom_components/releve."""


@pytest.fixture
def releve_api(aioclient_mock: AiohttpClientMocker) -> Serve:
    """Serve releve's API; call it again to change what it answers."""

    def serve(
        *,
        usage_points: list[dict[str, Any]] = USAGE_POINTS,
        state: dict[str, Any] = STATE,
        grid: dict[str, Any] | None = GRID,
        status: int = 200,
        exc: Exception | None = None,
    ) -> None:
        aioclient_mock.clear_requests()
        if exc is not None:
            aioclient_mock.get(f"{URL}/api/v1/usage-points", exc=exc)
            return
        aioclient_mock.get(f"{URL}/api/v1/usage-points", json=usage_points, status=status)
        aioclient_mock.get(f"{URL}/api/v1/usage-points/{PDL}/state", json=state)
        if grid is None:
            aioclient_mock.get(
                f"{URL}/api/v1/rte/state", json={"error": "grid signals are disabled"}, status=404
            )
        else:
            aioclient_mock.get(f"{URL}/api/v1/rte/state", json=grid)
        aioclient_mock.get(f"{URL}/healthz", json={"ok": True, "version": "0.2.0"})

    serve()
    return serve

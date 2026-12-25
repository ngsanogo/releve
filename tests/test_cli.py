"""The command line, end to end — the gateway is mocked at the HTTP layer."""

from __future__ import annotations

import logging
from datetime import timedelta
from pathlib import Path
from typing import Any

import pytest

from releve import __version__
from releve.cli import EXIT_BUSY, EXIT_CONFIG, EXIT_FAILURES, EXIT_OK, main
from releve.clock import paris_today, utc_now
from releve.config import default_config_path
from releve.domain import Consent, Dataset
from releve.gateway import GatewayClient
from releve.store import HaBoundary, Store
from releve.sync import exclusive_pass
from tests.conftest import PDL
from tests.fakes import HttpDouble

TODAY = paris_today(utc_now())  # the CLI runs on the real clock


def config(tmp_path: Path, history_days: int = 3) -> Path:
    path = tmp_path / "config.yaml"
    path.write_text(
        "gateway:\n  token: test-token\n  prefer_cache: false\n"
        f'usage_points:\n  - id: "{PDL}"\n    contract: false\n'
        f"sync:\n  history_days: {history_days}\n  rte_signals: false\n"
        f"storage:\n  path: {tmp_path / 'cache.db'}\n",
        encoding="utf-8",
    )
    return path


DAILY = f"/api/enedis/consumption/daily/{PDL}"


def ok(data: object) -> dict[str, Any]:
    return {"success": True, "data": data, "error": None}


def allow_consent(gateway: HttpDouble) -> None:
    gateway.on("/api/pdl", json=ok([{"usage_point_id": PDL, "name": "Home", "is_active": True}]))


@pytest.fixture
def gateway(monkeypatch: pytest.MonkeyPatch) -> HttpDouble:
    """Route the CLI's gateway client to an HTTP double."""
    double = HttpDouble()

    def with_double(*args: Any, **kwargs: Any) -> GatewayClient:
        return GatewayClient(*args, transport=double.transport, **kwargs)

    monkeypatch.setattr("releve.cli.GatewayClient", with_double)
    return double


def test_version(capsys: pytest.CaptureFixture[str]) -> None:
    assert main(["version"]) == EXIT_OK
    assert capsys.readouterr().out.strip() == __version__


def test_init_writes_a_private_starter_file_once(capsys: pytest.CaptureFixture[str]) -> None:
    assert main(["init"]) == EXIT_OK
    path = default_config_path()
    assert path.stat().st_mode & 0o777 == 0o600
    assert "gateway:" in path.read_text()
    assert main(["init"]) == EXIT_CONFIG
    assert "already exists" in capsys.readouterr().err
    assert main(["init", "--force"]) == EXIT_OK
    assert main(["init", "--stdout"]) == EXIT_OK
    assert capsys.readouterr().out.startswith("wrote")


def test_check(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    assert main(["check", "-c", str(config(tmp_path))]) == EXIT_OK
    out = capsys.readouterr().out
    assert f"usage point   : {PDL} ({PDL}): daily_consumption" in out
    assert "✔ ready" in out
    assert main(["check", "-c", str(tmp_path / "absent.yaml")]) == EXIT_CONFIG


def test_sync_then_status(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], gateway: HttpDouble
) -> None:
    path = config(tmp_path)
    start, end = TODAY - timedelta(days=3), TODAY
    points = [{"v": "5000", "d": str(start + timedelta(days=n))} for n in range(3)]
    measure = {"grandeurMetier": "CONS", "grandeurPhysique": "EA", "unite": "Wh", "points": points}
    allow_consent(gateway)
    gateway.on(DAILY, json=ok({"idPrm": PDL, "grandeur": [measure]}))
    assert main(["sync", "-c", str(path)]) == EXIT_OK
    assert f"✔ {PDL}: consent ok, daily_consumption +3" in capsys.readouterr().out

    assert main(["status", "-c", str(path)]) == EXIT_OK
    out = capsys.readouterr().out
    assert "calls today  : 2/45" in out
    assert "account (calls past the gateway's cache, shared by every usage point)" in out
    assert "calls today  : 1/45" in out  # the daily data, asked past the cache
    assert "  consent      : valid\n" in out
    assert f"daily_consumption : newest {end - timedelta(days=1)}, 0 days still to fetch" in out
    assert "confirmed gaps" not in out


def test_status_says_why_a_consent_is_invalid(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    path = config(tmp_path)
    refused = Consent(PDL, valid=False, information="inactive on the gateway account")
    Store.open(tmp_path / "cache.db").upsert_consent(refused, at=utc_now())

    assert main(["status", "-c", str(path)]) == EXIT_OK

    assert "  consent      : invalid — inactive on the gateway account\n" in capsys.readouterr().out


def test_status_names_confirmed_gaps(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    path = config(tmp_path, history_days=30)
    store = Store.open(tmp_path / "cache.db")
    store.add_confirmed_gaps(PDL, Dataset.DAILY_CONSUMPTION, [TODAY - timedelta(days=10)])
    assert main(["status", "-c", str(path)]) == EXIT_OK
    out = capsys.readouterr().out
    assert "1 confirmed gaps" in out


def test_a_configuration_written_for_the_historical_gateway_is_refused_with_what_to_do(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """Its address now serves web pages: every pass would fail on an answer nobody can read."""
    path = config(tmp_path)
    text = path.read_text(encoding="utf-8")
    old = "gateway:\n  version: 1\n  base_url: https://www.myelectricaldata.fr\n"
    path.write_text(text.replace("gateway:\n", old), encoding="utf-8")

    assert main(["check", "-c", str(path)]) == EXIT_CONFIG

    err = capsys.readouterr().err
    assert "gateway.version: only 2 is left — the historical gateway (1) has closed" in err
    assert "gateway.base_url: the historical gateway's address, which has closed" in err
    path.write_text(text.replace("gateway:\n", "gateway:\n  version: 2\n"), encoding="utf-8")
    assert main(["check", "-c", str(path)]) == EXIT_OK  # the files that name it still load
    assert "gateway       : https://www.v2.myelectricaldata.fr/api (token set)" in (
        capsys.readouterr().out
    )


def test_purge_cache_deletes_the_whole_remote_cache_of_a_usage_point(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], gateway: HttpDouble
) -> None:
    path = str(config(tmp_path))
    remote = f"/api/enedis/cache/{PDL}"
    gateway.on(remote, method="DELETE", json=ok({"success": True, "deleted_keys": 3}))

    assert main(["purge-cache", "-c", path, PDL]) == EXIT_OK
    assert main(["purge-cache", "-c", path, PDL, "--resource", "all"]) == EXIT_OK  # as before

    assert gateway.calls(remote, method="DELETE") == 2
    assert f"✔ purged the remote cache of {PDL}" in capsys.readouterr().out
    assert main(["purge-cache", "-c", path, "1234"]) == EXIT_CONFIG  # not a PDL: nothing sent
    gateway.on(remote, method="DELETE", status=500, text="oops")
    assert main(["purge-cache", "-c", path, PDL]) == EXIT_FAILURES


def test_a_failing_sync_exits_1_and_a_busy_one_exits_3(tmp_path: Path, gateway: HttpDouble) -> None:
    path = config(tmp_path, history_days=1)
    allow_consent(gateway)
    gateway.on(DAILY, status=403, json={})
    assert main(["sync", "-c", str(path)]) == EXIT_FAILURES
    Store.open(tmp_path / "cache.db")
    with exclusive_pass(tmp_path / "cache.db"):
        assert main(["sync", "-c", str(path)]) == EXIT_BUSY


def test_ha_boundary_show_and_set(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    path = str(config(tmp_path))
    assert main(["ha-boundary", "-c", path]) == EXIT_OK
    assert "no boundary pinned yet" in capsys.readouterr().out
    assert (
        main(["ha-boundary", "-c", path, "--set", "archive:series", "2026-08-28", "1234.567"])
        == EXIT_OK
    )
    assert main(["ha-boundary", "-c", path, "--set", "archive:fresh", "none", "0"]) == EXIT_OK
    assert main(["ha-boundary", "-c", path]) == EXIT_OK
    out = capsys.readouterr().out
    assert "archive:series: owned after 2026-08-28, from 1234.567 kWh, for the next" in out
    assert "archive:fresh: owned after its start, from 0.000 kWh" in out
    assert (
        main(["ha-boundary", "-c", path, "--set", "archive:series", "yesterday", "1"])
        == EXIT_CONFIG
    )


def test_serve_runs_the_web_interface_with_a_scheduler(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    served: dict[str, Any] = {}

    def fake_uvicorn_run(app: Any, **options: Any) -> None:
        served.update(options, app=app)

    monkeypatch.setattr("releve.cli.uvicorn.run", fake_uvicorn_run)
    caplog.set_level(logging.INFO)
    path = config(tmp_path)
    path.write_text(path.read_text() + "web:\n  host: 0.0.0.0\n", encoding="utf-8")

    assert main(["serve", "-c", str(path)]) == EXIT_OK

    assert served["host"] == "0.0.0.0"  # noqa: S104 — what the configuration asked for
    assert served["log_config"] is None
    assert served["app"].routes
    # Said once, at the level of a fact: the image always listens on 0.0.0.0, and
    # there the published port decides who reaches it — releve cannot know.
    (start,) = [r for r in caplog.records if r.name == "releve.cli"]
    assert start.levelno == logging.INFO
    assert "http://0.0.0.0:8080 (no authentication" in start.getMessage()


def test_backup_copies_the_database_without_touching_it(
    tmp_path: Path, capfdbinary: pytest.CaptureFixture[bytes]
) -> None:
    path = str(config(tmp_path))
    assert main(["backup", "-c", path, str(tmp_path / "early.db")]) == EXIT_CONFIG  # no database
    assert not (tmp_path / "cache.db").exists()  # and a backup never creates one

    Store.open(tmp_path / "cache.db").set_ha_boundary(
        HaBoundary("archive:series", TODAY, 1234.567), restart_sinks=None
    )
    copy = tmp_path / "copy.db"
    assert main(["backup", "-c", path, str(copy)]) == EXIT_OK
    assert copy.stat().st_mode & 0o777 == 0o600
    assert Store.open(copy).ha_boundaries() == Store.open(tmp_path / "cache.db").ha_boundaries()
    assert main(["backup", "-c", path, str(copy)]) == EXIT_CONFIG  # never overwrites

    capfdbinary.readouterr()
    assert main(["backup", "-c", path, "-"]) == EXIT_OK
    streamed = capfdbinary.readouterr().out
    assert streamed.startswith(b"SQLite format 3\x00")
    assert len(streamed) == copy.stat().st_size

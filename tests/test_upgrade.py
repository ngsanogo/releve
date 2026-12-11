"""A database left by an older schema upgrades cleanly under the current code."""

from __future__ import annotations

import sqlite3
from contextlib import closing
from datetime import UTC, date, datetime, timedelta
from pathlib import Path

from releve.domain import DailyEnergy, Direction
from releve.store import Store, migrations

PDL = "01234567890123"
NOW = datetime(2026, 9, 15, 12, 0, tzinfo=UTC)
DAY = date(2026, 9, 14)


def _database_at_version(path: Path, version: int) -> None:
    """Apply the first `version` schema scripts and stamp user_version."""
    scripts = migrations()
    assert 1 <= version <= len(scripts)
    path.parent.mkdir(parents=True, exist_ok=True)
    with closing(sqlite3.connect(path)) as conn, conn:
        for script in scripts[:version]:
            conn.executescript(script)
        conn.execute(f"PRAGMA user_version = {version}")


def test_upgrade_from_each_prior_schema_version(tmp_path: Path) -> None:
    """Opening an older cache applies the remaining migrations and stays usable."""
    total = len(migrations())
    for version in range(1, total):
        database = tmp_path / f"v{version}.db"
        _database_at_version(database, version)
        with closing(sqlite3.connect(database)) as conn, conn:
            conn.execute(
                "INSERT INTO run (id, started_at, finished_at) VALUES (1, ?, ?)",
                (int(NOW.timestamp()), int(NOW.timestamp())),
            )
            conn.execute(
                "INSERT INTO daily_energy "
                "(usage_point, day, direction, wh, run_id) "
                "VALUES (?, ?, ?, ?, 1)",
                (PDL, DAY.isoformat(), "consumption", 1000),
            )

        store = Store.open(database)
        with closing(sqlite3.connect(database)) as conn:
            assert conn.execute("PRAGMA user_version").fetchone()[0] == total

        points = store.daily(PDL, Direction.CONSUMPTION, DAY, DAY + timedelta(days=1))
        assert points == [DailyEnergy(PDL, Direction.CONSUMPTION, DAY, 1000)]

"""InfluxDB / VictoriaMetrics: line protocol and incremental delivery."""

from __future__ import annotations

import json
from datetime import date, timedelta

import httpx2
import pytest

from releve.clock import at_paris_hour, day_start
from releve.config import InfluxSettings
from releve.domain import DailyEnergy, Direction, LoadCurvePoint, PowerPeak
from releve.errors import ExportError
from releve.exporters.influxdb import (
    LINES_PER_REQUEST,
    InfluxExporter,
    delete_predicate,
    line_protocol,
)
from releve.store import Store
from tests.conftest import NOW, PDL
from tests.fakes import curve_of

DAY = date(2026, 9, 10)
C = Direction.CONSUMPTION


def test_line_protocol_series_and_escaping() -> None:
    end = day_start(DAY) + timedelta(minutes=30)
    lines = line_protocol(
        "my energy,v2",
        [DailyEnergy(PDL, C, DAY, 5250)],
        [LoadCurvePoint(PDL, Direction.PRODUCTION, end, 752)],
        [PowerPeak(PDL, DAY, 6100, at_paris_hour(DAY, 19))],
    )
    assert lines == [
        f"my\\ energy\\,v2,usage_point={PDL},direction=consumption,kind=daily wh=5250i 1788991200",
        (
            f"my\\ energy\\,v2,usage_point={PDL},direction=production,kind=load_curve"
            " watts=752i 1788993000"
        ),
        f"my\\ energy\\,v2,usage_point={PDL},kind=max_power va=6100i 1788991200",
    ]


class Endpoint:
    def __init__(
        self, status: int = 204, delete_status: int = 204, first_write_status: int | None = None
    ) -> None:
        self.status = status
        self.delete_status = delete_status
        self.first_write_status = first_write_status
        self.requests: list[httpx2.Request] = []

    def __call__(self, request: httpx2.Request) -> httpx2.Response:
        self.requests.append(request)
        deleting = request.url.path.endswith("/delete")
        status = self.delete_status if deleting else self.status
        writes = [r for r in self.requests if not r.url.path.endswith("/delete")]
        if not deleting and len(writes) == 1 and self.first_write_status is not None:
            status = self.first_write_status
        if status == 422:
            text = "partial write: points beyond retention policy dropped=12"
            return httpx2.Response(status, json={"code": "unprocessable entity", "message": text})
        return httpx2.Response(status, text="" if status < 300 else "bucket not found")

    def paths(self) -> list[str]:
        return [request.url.path for request in self.requests]


def exporter(endpoint: Endpoint, **settings: str) -> InfluxExporter:
    configured = InfluxSettings(enabled=True, url="http://influx.test/api/v2/write", **settings)
    return InfluxExporter(configured, transport=httpx2.MockTransport(endpoint))


def test_changes_are_written_in_batches_with_credentials(store: Store) -> None:
    run = store.start_run(NOW)
    curve = [
        LoadCurvePoint(PDL, C, day_start(DAY) + timedelta(minutes=30 * k), k)
        for k in range(1, LINES_PER_REQUEST + 2)
    ]
    store.upsert_curve(run, curve)
    endpoint = Endpoint()

    summary = exporter(endpoint, token="tok", org="home", bucket="energy").export(
        store, after_run=0, up_to_run=run
    )

    assert summary == f"{LINES_PER_REQUEST + 1} points written"
    assert [len(r.content.splitlines()) for r in endpoint.requests] == [LINES_PER_REQUEST, 1]
    first = endpoint.requests[0]
    assert first.headers["Authorization"] == "Token tok"
    assert dict(first.url.params) == {"precision": "s", "org": "home", "bucket": "energy"}


def test_nothing_changed_means_no_request(store: Store) -> None:
    endpoint = Endpoint()
    assert exporter(endpoint).export(store, after_run=0, up_to_run=5) == "no change"
    assert endpoint.requests == []


def test_a_refusal_or_an_unreachable_endpoint_is_an_export_error(store: Store) -> None:
    run = store.start_run(NOW)
    store.upsert_daily(run, [DailyEnergy(PDL, C, DAY, 1)])
    with pytest.raises(ExportError, match="HTTP 404"):
        exporter(Endpoint(404)).export(store, after_run=0, up_to_run=run)

    def unreachable(request: httpx2.Request) -> httpx2.Response:
        raise httpx2.ConnectError("refused", request=request)

    offline = InfluxExporter(
        InfluxSettings(enabled=True), transport=httpx2.MockTransport(unreachable)
    )
    with pytest.raises(ExportError, match="unreachable"):
        offline.export(store, after_run=0, up_to_run=run)


def drop_a_point(store: Store) -> tuple[LoadCurvePoint, int, int]:
    """Cache a day with a point off its grid, then the day's complete grid, which drops it."""
    orphan = LoadCurvePoint(PDL, C, day_start(DAY) + timedelta(minutes=10), 999)
    complete = curve_of(PDL, C, DAY)
    first, second = store.start_run(NOW), store.start_run(NOW)
    store.upsert_curve(first, [orphan, *complete[:-1]])
    store.upsert_curve(second, complete)
    return orphan, first, second


def test_a_dropped_curve_point_is_deleted_before_the_changes_are_written(store: Store) -> None:
    orphan, first, second = drop_a_point(store)
    endpoint = Endpoint()

    summary = exporter(endpoint, token="tok", org="home", bucket="energy").export(
        store, after_run=first, up_to_run=second
    )

    assert summary == "1 points written, 1 dropped load-curve points deleted"
    assert endpoint.paths() == ["/api/v2/delete", "/api/v2/write"]
    deletion = endpoint.requests[0]
    assert deletion.headers["Authorization"] == "Token tok"
    assert dict(deletion.url.params) == {"org": "home", "bucket": "energy"}
    assert json.loads(deletion.content) == {
        "start": "2026-09-09T22:10:00Z",
        "stop": "2026-09-09T22:10:01Z",
        "predicate": delete_predicate("energy", orphan),
    }


def test_a_destination_that_cannot_delete_still_gets_the_changes(store: Store) -> None:
    """VictoriaMetrics has no delete endpoint: say so, and deliver the rest."""
    _, first, second = drop_a_point(store)
    endpoint = Endpoint(delete_status=400)

    summary = exporter(endpoint).export(store, after_run=first, up_to_run=second)

    assert summary.startswith("1 points written; 1 dropped load-curve points NOT deleted: ")
    assert "HTTP 400" in summary
    assert endpoint.paths() == ["/api/v2/delete", "/api/v2/write"]


def test_a_failing_deletion_is_an_export_error_and_nothing_is_written(store: Store) -> None:
    _, first, second = drop_a_point(store)
    endpoint = Endpoint(delete_status=503)
    with pytest.raises(ExportError, match="delete failed"):
        exporter(endpoint).export(store, after_run=first, up_to_run=second)
    assert endpoint.paths() == ["/api/v2/delete"]


@pytest.mark.parametrize("status", [408, 429])
def test_a_throttled_deletion_is_tried_again_not_given_up(store: Store, status: int) -> None:
    """Only a refusal is final; a busy destination is asked again at the next pass."""
    _, first, second = drop_a_point(store)
    with pytest.raises(ExportError, match=f"HTTP {status}"):
        exporter(Endpoint(delete_status=status)).export(store, after_run=first, up_to_run=second)


def test_points_the_destination_rejects_do_not_hold_back_the_others(store: Store) -> None:
    """InfluxDB writes a batch's acceptable points and answers 422 for the rest (beyond the
    bucket's retention, a type conflict): sending it again would be rejected again."""
    run = store.start_run(NOW)
    store.upsert_curve(
        run,
        [
            LoadCurvePoint(PDL, C, day_start(DAY) + timedelta(minutes=30 * k), k)
            for k in range(1, LINES_PER_REQUEST + 2)
        ],
    )
    endpoint = Endpoint(first_write_status=422)

    summary = exporter(endpoint).export(store, after_run=0, up_to_run=run)

    assert len(endpoint.requests) == 2  # the second batch went out
    assert summary.startswith(f"{LINES_PER_REQUEST + 1} points written; 1 batch partly rejected")
    assert "beyond retention policy" in summary


def test_without_a_write_path_there_is_no_delete_endpoint_to_guess(store: Store) -> None:
    _, first, second = drop_a_point(store)
    endpoint = Endpoint()
    configured = InfluxSettings(enabled=True, url="http://influx.test/ingest")
    summary = InfluxExporter(configured, transport=httpx2.MockTransport(endpoint)).export(
        store, after_run=first, up_to_run=second
    )
    assert "NOT deleted: no delete endpoint next to http://influx.test/ingest" in summary
    assert endpoint.paths() == ["/ingest"]


def test_the_delete_predicate_quotes_its_values() -> None:
    point = LoadCurvePoint(PDL, Direction.PRODUCTION, day_start(DAY), 1)
    assert delete_predicate('my "energy"\\', point) == (
        '_measurement="my \\"energy\\"\\\\" AND usage_point="01234567890123" '
        'AND direction="production" AND kind="load_curve"'
    )

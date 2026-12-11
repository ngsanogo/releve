"""The web interface: pages, JSON API, metrics, health and authentication."""

from __future__ import annotations

import base64
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from pathlib import Path

import pytest
from starlette.testclient import TestClient

from releve.clock import at_paris_hour
from releve.domain import (
    Consent,
    Contact,
    Contract,
    CustomerResource,
    DailyEnergy,
    Dataset,
    Direction,
    EcowattDay,
    EcowattHour,
    LoadCurvePoint,
    Period,
    PowerPeak,
    TempoColor,
    TempoDay,
    TempoPrice,
    TempoSeason,
)
from releve.quota import QuotaGovernor
from releve.scheduler import Scheduler
from releve.store import Store
from releve.web import create_app
from tests.conftest import NOW, PDL, FrozenClock, make_settings

TODAY = date(2026, 9, 12)
YESTERDAY = TODAY - timedelta(days=1)


@pytest.fixture
def client(database: Path, store: Store, governor: QuotaGovernor, clock: FrozenClock) -> TestClient:
    run = store.start_run(NOW)
    store.upsert_daily(run, [DailyEnergy(PDL, Direction.CONSUMPTION, YESTERDAY, 6125)])
    store.upsert_peaks(run, [PowerPeak(PDL, YESTERDAY, 6100, at_paris_hour(YESTERDAY, 19))])
    store.upsert_tempo([TempoDay(TODAY, "WHITE")])
    store.upsert_ecowatt([EcowattDay(TODAY, 2, "tendu")])
    store.record_event(run, NOW, PDL, True, "daily_consumption +1")
    store.advance_export_cursor("mqtt 127.0.0.1:1883", run, NOW, expected=0)
    store.block(PDL, NOW + timedelta(hours=2), "throttled upstream on daily_consumption")
    settings = make_settings(
        database,
        usage_points=[{"id": PDL, "name": "Home", "max_power": True}],
        sync={"rte_signals": True},
    )
    return TestClient(create_app(settings, store, governor, clock=clock))


def test_the_dashboard_tells_the_truth(client: TestClient) -> None:
    page = client.get("/")
    assert page.status_code == 200
    for fragment in (
        "Home",
        PDL,
        "WHITE",
        "tendu",
        "blocked until 2026-09-12 14:00",
        "daily_consumption +1",
        "mqtt 127.0.0.1:1883",
        "364",
        "Confirmed gaps",
        "Account calls past the gateway's cache today",
    ):
        assert fragment in page.text


def test_the_usage_point_page_and_unknown_usage_points(client: TestClient) -> None:
    page = client.get(f"/usage-points/{PDL}")
    assert page.status_code == 200
    assert "6.125" in page.text
    assert "6100" in page.text
    assert client.get("/usage-points/99999999999999").status_code == 404


def test_confirmed_gaps_show_on_the_dashboard_and_the_day_table(
    database: Path, store: Store, governor: QuotaGovernor, clock: FrozenClock
) -> None:
    """A settled day Enedis has nothing for is named, not shown as a blank day."""
    gap = TODAY - timedelta(days=10)
    store.add_confirmed_gaps(PDL, Dataset.DAILY_CONSUMPTION, [gap])
    store.add_confirmed_gaps(PDL, Dataset.MAX_POWER, [gap])
    settings = make_settings(
        database,
        usage_points=[{"id": PDL, "name": "Home", "max_power": True}],
        sync={"rte_signals": False},
    )
    client = TestClient(create_app(settings, store, governor, clock=clock))
    dashboard = client.get("/")
    assert dashboard.status_code == 200
    assert "Confirmed gaps" in dashboard.text
    assert client.get("/api/v1/usage-points").json()[0]["status"] == [
        {
            "dataset": "daily_consumption",
            "newest": None,
            "missing": 364,
            "confirmed_gaps": 1,
        },
        {
            "dataset": "max_power",
            "newest": None,
            "missing": 364,
            "confirmed_gaps": 1,
        },
    ]
    page = client.get(f"/usage-points/{PDL}")
    assert page.status_code == 200
    assert str(gap) in page.text
    assert ">gap<" in page.text


def test_the_json_api(client: TestClient) -> None:
    daily = client.get(
        f"/api/v1/usage-points/{PDL}/daily", params={"start": "2026-09-01", "end": "2026-09-12"}
    )
    assert daily.json() == [{"day": "2026-09-11", "wh": 6125, "direction": "consumption"}]
    production = client.get(
        f"/api/v1/usage-points/{PDL}/daily",
        params={"start": "2026-09-01", "end": "2026-09-12", "direction": "production"},
    )
    assert production.json() == []
    rte = {"start": "2026-09-12", "end": "2026-09-13"}
    assert client.get("/api/v1/rte/tempo", params=rte).json() == [
        {"day": "2026-09-12", "color": "WHITE"}
    ]
    assert client.get("/api/v1/rte/ecowatt", params=rte).json() == [
        {"day": "2026-09-12", "value": 2, "message": "tendu"}
    ]


def test_the_state_api_serves_what_mqtt_publishes(client: TestClient) -> None:
    """The Home Assistant integration reads these three routes."""
    assert client.get("/api/v1/usage-points").json() == [
        {
            "id": PDL,
            "name": "Home",
            "datasets": ["daily_consumption", "max_power"],
            "last_success": "2026-09-12T10:00:00+00:00",
            "status": [
                {
                    "dataset": "daily_consumption",
                    "newest": "2026-09-11",
                    "missing": 364,
                    "confirmed_gaps": 0,
                },
                {
                    "dataset": "max_power",
                    "newest": "2026-09-11",
                    "missing": 364,
                    "confirmed_gaps": 0,
                },
            ],
        }
    ]
    assert client.get(f"/api/v1/usage-points/{PDL}/state").json() == {
        "energy_yesterday_kwh": 6.125,
        "energy_last_7_days_kwh": None,  # six days are missing: unknown, not a small week
        "energy_last_30_days_kwh": None,
        "latest_day": "2026-09-11",
        "max_power_yesterday_va": 6100,
    }
    assert client.get("/api/v1/rte/state").json() == {
        "day": "2026-09-12",
        "tempo_today": "WHITE",
        "ecowatt_today": 2,
        "ecowatt_message": "tendu",
        "tempo_days_left_blue": None,
        "tempo_days_left_white": None,
        "tempo_days_left_red": None,
        "tempo_prices": None,
    }
    unknown = client.get("/api/v1/usage-points/99999999999999/state")
    assert unknown.status_code == 404
    assert unknown.json() == {"error": "unknown usage point"}


def test_the_grid_state_is_absent_when_grid_signals_are_off(
    database: Path, store: Store, governor: QuotaGovernor, clock: FrozenClock
) -> None:
    settings = make_settings(database, sync={"rte_signals": False})
    answer = TestClient(create_app(settings, store, governor, clock=clock)).get("/api/v1/rte/state")
    assert answer.status_code == 404
    assert "disabled" in answer.json()["error"]


@pytest.mark.parametrize(
    ("params", "error"),
    [
        ({"end": "2026-09-12"}, "missing query parameter 'start'"),
        ({"start": "2026-13-01", "end": "2026-09-12"}, "must be dates"),
        ({"start": "2026-09-12", "end": "2026-09-12"}, "start must be before end"),
        ({"start": "2020-01-01", "end": "2026-09-12"}, "limited to 1096 days"),
        (
            {"start": "2026-09-01", "end": "2026-09-12", "direction": "sideways"},
            "direction must be",
        ),
    ],
)
def test_bad_api_requests_get_a_json_400(
    client: TestClient, params: dict[str, str], error: str
) -> None:
    response = client.get(f"/api/v1/usage-points/{PDL}/daily", params=params)
    assert response.status_code == 400
    assert error in response.json()["error"]


def test_metrics(client: TestClient) -> None:
    body = client.get("/metrics").text
    assert 'releve_gateway_daily_budget{bucket="rte"} 45' in body
    assert 'releve_gateway_calls_today{bucket="account"} 0' in body  # V2: shared by all
    assert f'releve_gateway_blocked_until_timestamp_seconds{{bucket="{PDL}"}} 1789214400' in body
    assert f'releve_missing_days{{usage_point="{PDL}",dataset="daily_consumption"}} 364' in body
    assert f'releve_confirmed_gaps{{usage_point="{PDL}",dataset="daily_consumption"}} 0' in body
    assert f'releve_last_success_timestamp_seconds{{subject="{PDL}"}} 1789207200' in body
    assert "e+" not in body  # timestamps are never rounded into scientific notation


def test_metrics_say_when_consent_runs_out(client: TestClient, store: Store) -> None:
    """Consent expires on a date: an alert can fire weeks before syncing stops."""
    assert "releve_consent_granted{" not in client.get("/metrics").text  # nothing cached yet
    store.upsert_consent(
        Consent(
            PDL,
            valid=True,
            expires_at=datetime(2027, 3, 1, tzinfo=UTC),
            call_number=3,
            quota_limit=50,
            quota_reached=False,
            quota_reset_at=None,
            last_call_at=NOW,
            banned=False,
            information="",
        ),
        at=NOW,
    )
    body = client.get("/metrics").text
    assert "# TYPE releve_consent_granted gauge" in body
    assert f'releve_consent_granted{{usage_point="{PDL}"}} 1' in body
    assert f'releve_consent_expires_timestamp_seconds{{usage_point="{PDL}"}} 1803859200' in body


def test_metrics_report_a_refused_consent_without_an_expiry(
    client: TestClient, store: Store
) -> None:
    store.upsert_consent(
        Consent(
            PDL,
            valid=True,
            expires_at=None,
            call_number=None,
            quota_limit=None,
            quota_reached=False,
            quota_reset_at=None,
            last_call_at=None,
            banned=True,
            information="banned upstream",
        ),
        at=NOW,
    )
    body = client.get("/metrics").text
    assert f'releve_consent_granted{{usage_point="{PDL}"}} 0' in body
    assert "releve_consent_expires_timestamp_seconds{" not in body


def test_health_reflects_the_scheduler(
    database: Path, store: Store, governor: QuotaGovernor, clock: FrozenClock
) -> None:
    settings = make_settings(database)
    scheduler = Scheduler(lambda: None, timedelta(hours=4), clock=clock)
    client = TestClient(create_app(settings, store, governor, scheduler, clock))

    assert client.get("/healthz").status_code == 503  # not started
    scheduler.start()
    try:
        assert client.get("/healthz").json() == {
            "ok": True,
            "version": client.get("/healthz").json()["version"],
        }
        clock.advance(timedelta(hours=9))
        assert client.get("/healthz").json() == {"ok": False, "reason": "scheduler stalled"}
    finally:
        scheduler.stop()


def test_the_auth_token_guards_everything_but_health(
    database: Path, store: Store, governor: QuotaGovernor, clock: FrozenClock
) -> None:
    settings = make_settings(database, web={"auth_token": "s3cret"})
    client = TestClient(create_app(settings, store, governor, clock=clock))

    denied = client.get("/metrics")
    assert denied.status_code == 401
    assert denied.headers["WWW-Authenticate"].startswith("Basic")
    assert client.get("/healthz").status_code == 200
    assert client.get("/metrics", headers={"Authorization": "Bearer s3cret"}).status_code == 200
    basic = base64.b64encode(b"anyone:s3cret").decode()
    assert client.get("/", headers={"Authorization": f"Basic {basic}"}).status_code == 200
    for header in (
        "Bearer wrong",
        "Basic !!!",
        f"Basic {base64.b64encode(b'no-colon').decode()}",
        "Digest x",
    ):
        assert client.get("/", headers={"Authorization": header}).status_code == 401
    assert (
        client.get("/static/style.css", headers={"Authorization": "Bearer s3cret"}).status_code
        == 200
    )


def test_hourly_ecowatt_is_served_per_paris_day(
    database: Path, store: Store, governor: QuotaGovernor, clock: FrozenClock
) -> None:
    store.upsert_ecowatt_hours(
        [
            EcowattHour(at_paris_hour(day, hour), day.day)
            for day in (YESTERDAY, TODAY)
            for hour in (0, 23)
        ]
    )
    api = TestClient(create_app(make_settings(database), store, governor, clock=clock))

    tomorrow = TODAY + timedelta(days=1)
    answer = api.get(
        "/api/v1/rte/ecowatt/hours", params={"start": str(TODAY), "end": str(tomorrow)}
    )

    assert answer.json() == [
        {"at": "2026-09-11T22:00:00+00:00", "value": 12},
        {"at": "2026-09-12T21:00:00+00:00", "value": 12},
    ]


def test_the_usage_point_page_shows_customer_data_that_could_not_be_fetched(
    database: Path, store: Store, governor: QuotaGovernor, clock: FrozenClock
) -> None:
    detail = "identity: the gateway holds nothing for it (HTTP 404)"
    store.record_customer_failure(PDL, CustomerResource.IDENTITY, at=NOW, detail=detail)
    for enabled in (True, False):
        settings = make_settings(database, usage_points=[{"id": PDL, "identity": enabled}])
        page = TestClient(create_app(settings, store, governor, clock=clock)).get(
            f"/usage-points/{PDL}"
        )
        assert (detail in page.text) is enabled


def test_customer_data_is_served_only_while_enabled(
    database: Path, store: Store, governor: QuotaGovernor, clock: FrozenClock
) -> None:
    store.upsert_contact(Contact(PDL, phone="0102030405", email="a@b.c"), at=NOW)
    for enabled, status in ((True, 200), (False, 404)):
        settings = make_settings(database, usage_points=[{"id": PDL, "contact": enabled}])
        api = TestClient(create_app(settings, store, governor, clock=clock))
        assert api.get(f"/api/v1/usage-points/{PDL}/contact").status_code == status


def test_the_state_api_with_everything_a_usage_point_can_publish(
    database: Path, store: Store, governor: QuotaGovernor, clock: FrozenClock
) -> None:
    """Every key the Home Assistant integration builds a sensor on, with a value behind it."""
    run = store.start_run(NOW)
    week = [YESTERDAY - timedelta(days=offset) for offset in range(7)]
    store.upsert_daily(
        run,
        [DailyEnergy(PDL, Direction.CONSUMPTION, day, 10_000) for day in week]
        + [DailyEnergy(PDL, Direction.PRODUCTION, YESTERDAY, 2_500)],
    )
    # Yesterday's curve, flat at 1 kW: 8 off-peak hours (22h-6h) and 16 peak hours.
    midnight = at_paris_hour(YESTERDAY, 0)
    store.upsert_curve(
        run,
        [
            LoadCurvePoint(PDL, Direction.CONSUMPTION, midnight + timedelta(minutes=30 * n), 1000)
            for n in range(1, 49)
        ],
    )
    store.upsert_consent(
        Consent(
            PDL,
            valid=True,
            expires_at=datetime(2027, 3, 1, tzinfo=UTC),
            call_number=12,
            quota_limit=50,
            quota_reached=False,
            quota_reset_at=None,
            last_call_at=NOW,
            banned=False,
            information="",
        ),
        at=NOW,
    )
    store.upsert_contract(
        Contract(
            PDL,
            subscribed_power="9 kVA",
            distribution_tariff="BTINFCUST",
            offpeak_hours="HC (22H00-6H00)",
            contract_status="SERVC",
            meter_type="AMM",
        ),
        at=NOW,
    )
    settings = make_settings(
        database,
        usage_points=[
            {"id": PDL, "consumption_detail": True, "production": True, "max_power": True}
        ],
    )
    api = TestClient(create_app(settings, store, governor, clock=clock))

    assert api.get(f"/api/v1/usage-points/{PDL}/state").json() == {
        "consent_valid": True,
        "consent_banned": False,
        "consent_expires_at": "2027-03-01T00:00:00+00:00",
        "quota_reached": False,
        "quota_limit": 50,
        "call_number": 12,
        "subscribed_power": "9 kVA",
        "distribution_tariff": "BTINFCUST",
        "offpeak_hours": "HC (22H00-6H00)",
        "contract_status": "SERVC",
        "meter_type": "AMM",
        "energy_yesterday_peak_kwh": 16.0,
        "energy_yesterday_offpeak_kwh": 8.0,
        "energy_yesterday_kwh": 10.0,
        "energy_last_7_days_kwh": 70.0,
        "energy_last_30_days_kwh": None,
        "latest_day": "2026-09-11",
        "max_power_yesterday_va": None,  # enabled, nothing cached yet: unknown
        "production_yesterday_kwh": 2.5,
        "production_last_7_days_kwh": None,
        "production_last_30_days_kwh": None,
        "latest_production_day": "2026-09-11",
    }
    consent = api.get(f"/api/v1/usage-points/{PDL}/consent").json()
    assert consent["expires_at"] == "2027-03-01T00:00:00+00:00"
    assert api.get(f"/api/v1/usage-points/{PDL}/contract").json()["subscribed_power"] == "9 kVA"


def test_an_unreadable_offpeak_schedule_leaves_the_split_unknown(
    database: Path, store: Store, governor: QuotaGovernor, clock: FrozenClock
) -> None:
    store.upsert_contract(Contract(PDL, offpeak_hours="whenever it suits"), at=NOW)
    settings = make_settings(database, usage_points=[{"id": PDL, "consumption_detail": True}])
    state = (
        TestClient(create_app(settings, store, governor, clock=clock))
        .get(f"/api/v1/usage-points/{PDL}/state")
        .json()
    )
    assert state["energy_yesterday_peak_kwh"] is None
    assert state["energy_yesterday_offpeak_kwh"] is None


def test_the_grid_state_with_a_season_and_prices(client: TestClient, store: Store) -> None:
    store.upsert_tempo_season(
        TempoSeason({TempoColor.BLUE: 200, TempoColor.WHITE: 40, TempoColor.RED: 22}), at=NOW
    )
    store.upsert_tempo_prices(
        [
            TempoPrice(TempoColor.RED, Period.PEAK, Decimal("0.7562")),
            TempoPrice(TempoColor.BLUE, Period.OFFPEAK, Decimal("0.1296")),
        ],
        at=NOW,
    )
    state = client.get("/api/v1/rte/state").json()
    assert (state["tempo_days_left_blue"], state["tempo_days_left_white"]) == (200, 40)
    assert state["tempo_days_left_red"] == 22
    assert state["tempo_prices"] == {"red_peak": 0.7562, "blue_offpeak": 0.1296}
    assert client.get("/api/v1/rte/tempo/season").json() == {"blue": 200, "white": 40, "red": 22}
    assert {"color": "RED", "period": "peak", "euros_per_kwh": "0.7562"} in client.get(
        "/api/v1/rte/tempo/prices"
    ).json()


def test_what_is_not_cached_yet_is_a_404(client: TestClient) -> None:
    for path in (
        f"/api/v1/usage-points/{PDL}/consent",
        f"/api/v1/usage-points/{PDL}/contract",
        "/api/v1/rte/tempo/season",
        "/api/v1/rte/tempo/prices",
    ):
        answer = client.get(path)
        assert answer.status_code == 404, path
        assert "not cached yet" in answer.json()["error"], path


def test_the_curve_and_max_power_apis(client: TestClient, store: Store) -> None:
    end = at_paris_hour(YESTERDAY, 19)
    store.upsert_curve(
        store.start_run(NOW), [LoadCurvePoint(PDL, Direction.CONSUMPTION, end, 2400)]
    )
    window = {"start": "2026-09-11", "end": "2026-09-12"}
    assert client.get(f"/api/v1/usage-points/{PDL}/curve", params=window).json() == [
        {"end": "2026-09-11T17:00:00+00:00", "watts": 2400, "direction": "consumption"}
    ]
    production = client.get(
        f"/api/v1/usage-points/{PDL}/curve", params=window | {"direction": "production"}
    )
    assert production.json() == []
    assert (
        client.get(
            f"/api/v1/usage-points/{PDL}/curve", params=window | {"direction": "up"}
        ).status_code
        == 400
    )
    assert client.get(f"/api/v1/usage-points/{PDL}/max-power", params=window).json() == [
        {"day": "2026-09-11", "va": 6100, "at": "2026-09-11T17:00:00+00:00"}
    ]


def test_a_contract_turned_off_is_no_longer_served(
    database: Path, store: Store, governor: QuotaGovernor, clock: FrozenClock
) -> None:
    """The cached contract stays in the database, but stops being served or used."""
    store.upsert_contract(
        Contract(PDL, subscribed_power="9 kVA", offpeak_hours="HC (22H00-6H00)"), at=NOW
    )
    for enabled, status in ((True, 200), (False, 404)):
        settings = make_settings(
            database,
            usage_points=[{"id": PDL, "contract": enabled, "consumption_detail": True}],
        )
        api = TestClient(create_app(settings, store, governor, clock=clock))
        assert api.get(f"/api/v1/usage-points/{PDL}/contract").status_code == status
        state = api.get(f"/api/v1/usage-points/{PDL}/state").json()
        assert ("subscribed_power" in state) is enabled
        assert ("energy_yesterday_offpeak_kwh" in state) is enabled
        assert ("9 kVA" in api.get(f"/usage-points/{PDL}").text) is enabled


def test_a_token_beyond_ascii_works_as_a_bearer_token(
    database: Path, store: Store, governor: QuotaGovernor, clock: FrozenClock
) -> None:
    """HTTP clients send header bytes as UTF-8; the server reads them as latin-1."""
    settings = make_settings(database, web={"auth_token": "sécret"})
    client = TestClient(create_app(settings, store, governor, clock=clock))
    bearer = {"Authorization": "Bearer sécret".encode()}
    assert client.get("/metrics", headers=bearer).status_code == 200  # type: ignore[arg-type]
    basic = base64.b64encode("anyone:sécret".encode()).decode()
    assert client.get("/metrics", headers={"Authorization": f"Basic {basic}"}).status_code == 200
    wrong = {"Authorization": b"Bearer secret"}
    assert client.get("/metrics", headers=wrong).status_code == 401  # type: ignore[arg-type]

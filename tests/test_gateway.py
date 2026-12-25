"""The gateway client against a mocked HTTP layer.

Payload shapes are the gateway's own (MyElectricalData releases 2.35.2 and 2.64.2, read
in its source): every answer wrapped in {"success", "data", "error"}, Enedis' 2026 shapes.
"""

from __future__ import annotations

import logging
from collections.abc import Callable, Iterator
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from typing import Any

import httpx2
import pytest

from releve.clock import next_utc_midnight
from releve.config import GATEWAY_URL, GatewaySettings, Settings
from releve.domain import Consent, Dataset, Direction, Period, TempoColor
from releve.errors import (
    AuthError,
    GatewayError,
    GatewayQuotaSpentError,
    GatewayUnreachableError,
    NotFoundError,
    PeriodRefusedError,
    QuotaExhaustedError,
    ThrottledError,
    WindowRejectedError,
)
from releve.gateway import GatewayClient
from releve.quota import ACCOUNT_BUCKET, RTE_BUCKET, QuotaGovernor
from releve.store import Store
from releve.sync import backlog, run_pass
from tests.conftest import NOW, OTHER_PDL, PDL, FrozenClock, make_settings
from tests.fakes import HttpDouble, curve_of

BASE = "https://gateway.test/api"
C, P = Direction.CONSUMPTION, Direction.PRODUCTION
START, END = date(2026, 9, 8), date(2026, 9, 11)
TODAY = date(2026, 9, 12)
DAILY = f"/api/enedis/consumption/daily/{PDL}"
CURVE = f"/api/enedis/consumption/detail/{PDL}"


def ok(data: object) -> dict[str, Any]:
    return {"success": True, "data": data, "error": None, "timestamp": "2026-09-12T10:00:00"}


def failed(code: str, message: str = "", **extra: object) -> dict[str, Any]:
    error = {"code": code, "message": message, "field": None, "retry_at": None, "reason": None}
    return {"success": False, "data": None, "error": {**error, **extra}}


def measure(unit: str, *points: dict[str, str], metier: str = "CONS") -> dict[str, Any]:
    return {
        "idPrm": PDL,
        "periode": {"dateDebut": "2026-09-08", "dateFin": "2026-09-11"},
        "grandeur": [
            {
                "grandeurMetier": metier,
                "grandeurPhysique": "EA",
                "unite": unit,
                "points": list(points),
                "calendrier": [],
            }
        ],
    }


def curve_point(start: str, watts: str, step: str | None = "PT30M") -> dict[str, str]:
    point = {"v": watts, "d": start, "n": "B"}
    return {**point, "p": step} if step else point


def pdl_entry(**overrides: object) -> dict[str, Any]:
    return {"usage_point_id": PDL, "name": "Home", "is_active": True, **overrides}


@pytest.fixture
def mock() -> HttpDouble:
    return HttpDouble()


def gateway_client(
    mock: HttpDouble, governor: QuotaGovernor, clock: FrozenClock, *, prefer_cache: bool = True
) -> GatewayClient:
    settings = GatewaySettings(base_url=BASE, token="secret", prefer_cache=prefer_cache)
    return GatewayClient(settings, governor, clock=clock, transport=mock.transport)


@pytest.fixture
def client(
    mock: HttpDouble, governor: QuotaGovernor, clock: FrozenClock
) -> Iterator[GatewayClient]:
    with gateway_client(mock, governor, clock) as gateway:
        yield gateway


# -- configuration ------------------------------------------------------------------------
def test_the_gateway_has_one_address_unless_another_is_given() -> None:
    assert GatewaySettings().base_url == GATEWAY_URL == "https://www.v2.myelectricaldata.fr/api"
    assert GatewaySettings(base_url="").base_url == GATEWAY_URL
    assert GatewaySettings(base_url="https://elsewhere.test/api/").base_url == (
        "https://elsewhere.test/api"
    )
    with pytest.raises(ValueError, match="https"):
        GatewaySettings(base_url="http://gateway.test/api")


@pytest.mark.parametrize("version", [1, "1", 3])
def test_a_configuration_for_the_historical_gateway_says_what_to_change(version: object) -> None:
    """It has closed, and its address now serves web pages only: a file still written for
    it is refused with what to do, instead of failing every pass on an unreadable answer."""
    assert GatewaySettings(version=2).version == 2  # the files that say so still load
    with pytest.raises(ValueError, match=r"historical gateway \(1\) has closed: remove this key"):
        GatewaySettings(version=version)
    for address in ("https://www.myelectricaldata.fr", "https://www.myelectricaldata.fr/"):
        with pytest.raises(ValueError, match="historical gateway's address"):
            GatewaySettings(base_url=address)


# -- requests -----------------------------------------------------------------------------
def test_the_client_secret_is_a_bearer_token_and_2026_shapes_are_asked(
    mock: HttpDouble, client: GatewayClient, governor: QuotaGovernor
) -> None:
    mock.on("/api/pdl", json=ok([pdl_entry(usage_point_id="01234567890124"), pdl_entry()]))

    consent = client.consent(PDL)

    assert consent == Consent(PDL, valid=True, information="")
    request = mock.requests[-1]
    assert request.headers["Authorization"] == "Bearer secret"
    assert request.headers["X-MED-Format"] == "2026"
    assert governor.usage(PDL).used == 1


@pytest.mark.parametrize(
    ("entries", "information"),
    [
        ([], "not on the gateway account"),
        ([pdl_entry(is_active=False)], "inactive on the gateway account"),
    ],
)
def test_a_usage_point_missing_or_inactive_on_the_account_is_refused(
    mock: HttpDouble, client: GatewayClient, entries: list[object], information: str
) -> None:
    mock.on("/api/pdl", json=ok(entries))

    consent = client.consent(PDL)

    assert not consent.valid
    assert information in consent.information


def test_daily_energy_comes_out_of_the_envelope(
    mock: HttpDouble, client: GatewayClient, governor: QuotaGovernor
) -> None:
    mock.on(
        DAILY,
        json=ok(measure("Wh", {"v": "5250", "d": "2026-09-08"}, {"v": "6750", "d": "2026-09-09"})),
    )

    energy = client.daily(PDL, C, START, END)

    assert [(e.day, e.wh, e.direction) for e in energy] == [
        (date(2026, 9, 8), 5250, C),
        (date(2026, 9, 9), 6750, C),
    ]
    params = mock.requests[-1].url.params
    assert (params["start"], params["end"], params["use_cache"]) == (
        "2026-09-08",
        "2026-09-11",
        "true",
    )
    assert governor.usage(PDL).used == 1


def test_production_has_its_own_routes(mock: HttpDouble, client: GatewayClient) -> None:
    mock.on(
        f"/api/enedis/production/daily/{PDL}",
        json=ok(measure("Wh", {"v": "800", "d": "2026-09-08"}, metier="PROD")),
    )
    mock.on(
        f"/api/enedis/production/detail/{PDL}",
        json=ok(measure("W", curve_point("2026-09-08 12:00:00", "1200"), metier="PROD")),
    )

    assert [e.wh for e in client.daily(PDL, P, START, END)] == [800]
    assert [p.watts for p in client.load_curve(PDL, P, START, END)] == [1200]


def test_the_gateway_cache_is_bypassed_when_asked_or_not_preferred(
    mock: HttpDouble, governor: QuotaGovernor, clock: FrozenClock
) -> None:
    mock.on(CURVE, json=ok(measure("W")))
    mock.on(DAILY, json=ok(measure("Wh")))
    with gateway_client(mock, governor, clock) as gateway:
        gateway.load_curve(PDL, C, START, END, use_cache=False)
        assert mock.requests[-1].url.params["use_cache"] == "false"
    with gateway_client(mock, governor, clock, prefer_cache=False) as gateway:
        gateway.daily(PDL, C, START, END)
        assert mock.requests[-1].url.params["use_cache"] == "false"


def test_load_curve_points_are_moved_back_to_their_interval_end(
    mock: HttpDouble, client: GatewayClient
) -> None:
    """The gateway stamps a point at its interval START; releve keeps interval ENDS."""
    mock.on(
        CURVE,
        json=ok(
            measure(
                "W",
                curve_point("2026-09-08 00:00:00", "1000"),
                curve_point("2026-09-08T00:30:00", "1200"),
                curve_point("2026-09-08 01:30:00", "900", step=None),  # never moved: an end
            )
        ),
    )

    points = client.load_curve(PDL, C, START, END)

    assert [(p.end, p.watts) for p in points] == [
        (datetime(2026, 9, 7, 22, 30, tzinfo=UTC), 1000),
        (datetime(2026, 9, 7, 23, 0, tzinfo=UTC), 1200),
        (datetime(2026, 9, 7, 23, 30, tzinfo=UTC), 900),
    ]


def test_the_october_fall_back_keeps_both_repeated_hours(
    mock: HttpDouble, client: GatewayClient
) -> None:
    """The gateway moved Enedis' ends back in wall-clock time, so on 2026-10-25 its starts
    read 01:30, 02:00, 01:30, 02:00, 02:30: moved forward again, they are Enedis' ends."""
    starts = ["01:30", "02:00", "01:30", "02:00", "02:30"]
    mock.on(
        CURVE,
        json=ok(
            measure("W", *(curve_point(f"2026-10-25 {s}:00", str(n)) for n, s in enumerate(starts)))
        ),
    )

    points = client.load_curve(PDL, C, date(2026, 10, 25), date(2026, 10, 26))

    assert [p.end for p in points] == [
        datetime(2026, 10, 25, hour, minute, tzinfo=UTC)
        for hour, minute in ((0, 0), (0, 30), (1, 0), (1, 30), (2, 0))
    ]
    assert [p.watts for p in points] == [0, 1, 2, 3, 4]


def test_a_reading_given_twice_keeps_the_last_and_says_so(
    mock: HttpDouble, client: GatewayClient, caplog: pytest.LogCaptureFixture
) -> None:
    """Away from the October night a wall-clock time is one instant: it holds one reading."""
    mock.on(
        CURVE,
        json=ok(
            measure(
                "W",
                curve_point("2026-09-08 00:00:00", "1000"),
                curve_point("2026-09-08 00:00:00", "1100"),
            )
        ),
    )

    (point,) = client.load_curve(PDL, C, START, END)

    assert (point.end, point.watts) == (datetime(2026, 9, 7, 22, 30, tzinfo=UTC), 1100)
    assert "two readings end at 2026-09-07T22:30:00+00:00; keeping the last" in caplog.text


def test_a_load_curve_stamped_with_an_offset_is_refused(
    mock: HttpDouble, client: GatewayClient
) -> None:
    """Its stamps are wall-clock times moved by the step: an offset would be another shape."""
    mock.on(CURVE, json=ok(measure("W", curve_point("2026-09-08T00:00:00+02:00", "1000"))))
    with pytest.raises(GatewayError, match="timestamp carries an offset"):
        client.load_curve(PDL, C, START, END)


def test_other_steps_and_units_are_read_or_refused(mock: HttpDouble, client: GatewayClient) -> None:
    mock.on(CURVE, json=ok(measure("W", curve_point("2026-09-08 00:00:00", "600", "PT1H"))))
    (point,) = client.load_curve(PDL, C, START, END)
    assert point.end == datetime(2026, 9, 7, 23, 0, tzinfo=UTC)

    mock.on(DAILY, json=ok(measure("kWh", {"v": "5", "d": "2026-09-08"})))
    with pytest.raises(GatewayError, match="unit 'kWh'"):
        client.daily(PDL, C, START, END)
    mock.on(CURVE, json=ok(measure("W", curve_point("2026-09-08 00:00:00", "600", "P1D"))))
    with pytest.raises(GatewayError, match="step"):
        client.load_curve(PDL, C, START, END)


def test_max_power_peaks(mock: HttpDouble, client: GatewayClient) -> None:
    mock.on(
        f"/api/enedis/power/{PDL}",
        json=ok(measure("VA", {"v": "6510", "d": "2026-09-08 12:50:25"})),
    )

    (peak,) = client.max_power(PDL, START, END)

    assert (peak.day, peak.va) == (date(2026, 9, 8), 6510)
    assert peak.at == datetime(2026, 9, 8, 10, 50, 25, tzinfo=UTC)


@pytest.mark.parametrize(
    "data",
    [
        None,
        [],
        {"grandeur": "x"},
        {"grandeur": []},
        {"grandeur": [{"unite": "Wh", "points": "x"}]},
        {"grandeur": [{"unite": "Wh", "points": ["x"]}]},
        {"grandeur": [{"unite": "Wh", "points": [{"v": "1"}]}]},
        {"grandeur": [{"unite": "Wh", "points": [{"v": "1.5", "d": "2026-09-08"}]}]},
        {"grandeur": [{"unite": "Wh", "points": [{"v": "many", "d": "2026-09-08"}]}]},
        {"grandeur": [{"unite": "Wh", "points": [{"v": None, "d": "2026-09-08"}]}]},
        {"grandeur": [{"unite": "Wh", "points": [{"v": True, "d": "2026-09-08"}]}]},
        {"grandeur": [{"unite": "Wh", "points": [{"v": "1", "d": "yesterday"}]}]},
    ],
)
def test_malformed_measures_are_gateway_errors(
    mock: HttpDouble, client: GatewayClient, data: object
) -> None:
    mock.on(DAILY, json=ok(data))
    with pytest.raises(GatewayError, match="unexpected payload"):
        client.daily(PDL, C, START, END)


@pytest.mark.parametrize(
    ("route", "data", "ask"),
    [
        ("/api/pdl", {"usage_points": []}, lambda gateway: gateway.consent(PDL)),
        ("/api/pdl", [pdl_entry(is_active="perhaps")], lambda gateway: gateway.consent(PDL)),
        (f"/api/enedis/contract/{PDL}", ["x"], lambda gateway: gateway.contract(PDL)),
        (
            f"/api/enedis/contract/{PDL}",
            {"situation_contrat": ["x"]},
            lambda gateway: gateway.contract(PDL),
        ),
        (
            f"/api/enedis/address/{PDL}",
            {"address": "1 RUE DE LA PAIX"},
            lambda gateway: gateway.addresses(PDL),
        ),
        ("/api/tempo/days", {"days": []}, lambda gateway: gateway.tempo(START, END)),
        (
            "/api/tempo/days",
            [{"date": "2026-09-08", "color": 3}],
            lambda gateway: gateway.tempo(START, END),
        ),
        ("/api/energy/providers", {"providers": []}, lambda gateway: gateway.tempo_prices()),
    ],
)
def test_malformed_answers_are_gateway_errors(
    mock: HttpDouble,
    client: GatewayClient,
    route: str,
    data: object,
    ask: Callable[[GatewayClient], object],
) -> None:
    """An answer of another shape is refused whole: nothing of it reaches the cache."""
    mock.on(route, json=ok(data))
    with pytest.raises(GatewayError, match="unexpected payload"):
        ask(client)


# -- failures -----------------------------------------------------------------------------
def test_a_spent_quota_blocks_until_utc_midnight(
    mock: HttpDouble, client: GatewayClient, governor: QuotaGovernor
) -> None:
    mock.on(DAILY, json=failed("RATE_LIMIT_EXCEEDED", "Daily rate limit exceeded (50/50)."))

    with pytest.raises(GatewayQuotaSpentError):
        client.daily(PDL, C, START, END)

    assert governor.usage(PDL).blocked_until == next_utc_midnight(NOW)


@pytest.mark.parametrize("success", [False, True])  # True: PARTIAL_DATA, some days cached
def test_an_enedis_throttle_blocks_until_its_retry_time(
    mock: HttpDouble, client: GatewayClient, governor: QuotaGovernor, success: bool
) -> None:
    code = "PARTIAL_DATA" if success else "ENEDIS_RATE_LIMITED"
    answer = failed(code, retry_at="2026-09-12T12:00:00Z", reason="hourly_limit")
    mock.on(CURVE, json={**answer, "success": success})

    with pytest.raises(ThrottledError) as raised:
        client.load_curve(PDL, C, START, END)

    retry_at = datetime(2026, 9, 12, 12, 0, tzinfo=UTC)
    assert raised.value.retry_at == retry_at
    assert governor.usage(PDL).blocked_until == retry_at


def test_a_partial_answer_without_retry_time_is_asked_again_next_pass(
    mock: HttpDouble, client: GatewayClient, governor: QuotaGovernor
) -> None:
    """Never a short answer taken whole: its missing days would become gaps."""
    mock.on(DAILY, json={**failed("PARTIAL_DATA"), "success": True, "data": measure("Wh")})

    with pytest.raises(GatewayError, match="partial answer") as raised:
        client.daily(PDL, C, START, END)

    assert type(raised.value) is GatewayError
    assert governor.usage(PDL).blocked_until is None


@pytest.mark.parametrize(
    ("answer", "error", "fragment"),
    [
        (failed("ACCESS_DENIED"), AuthError, "not on this gateway account"),
        (failed("ENEDIS_ACCESS_DENIED"), AuthError, "consent"),
        (failed("NO_DATA"), NotFoundError, "holds nothing"),
        # A request the gateway finds malformed: nothing says which of its days are at fault.
        (failed("INVALID_DATE_RANGE"), WindowRejectedError, "refused the window"),
        # A period that starts too early, for the gateway or for Enedis.
        (failed("DATE_TOO_OLD"), PeriodRefusedError, "DATE_TOO_OLD"),
        (failed("ADAM-ERR0123"), PeriodRefusedError, "ADAM-ERR0123"),
        (
            failed("ENEDIS_ERROR", "ADAM-ERR0123 for 2020-01-01 to 2020-02-01"),
            PeriodRefusedError,
            "ADAM-ERR0123",
        ),
        (failed("ENEDIS_ERROR", "ADAM-DC-0042: Jean Dupont"), GatewayError, "ENEDIS_ERROR"),
        (failed("ENEDIS_UNAVAILABLE"), GatewayError, "Enedis is unavailable"),
        (failed("<b>odd</b>"), GatewayError, "an error"),
        ({"success": False}, GatewayError, "an error"),
    ],
)
def test_failures_in_the_envelope_are_typed(
    mock: HttpDouble,
    client: GatewayClient,
    answer: dict[str, Any],
    error: type[GatewayError],
    fragment: str,
) -> None:
    mock.on(DAILY, json=answer)

    with pytest.raises(error, match=fragment) as raised:
        client.daily(PDL, C, START, END)

    assert type(raised.value) is error
    assert "Dupont" not in str(raised.value)  # the gateway's messages may echo personal data


# What Enedis answers for a range it has nothing for, as the gateway words it: Enedis' own
# 404 body (observed live), httpx's wording when that body is unreadable, the code of the
# APIs Enedis retired.
NOTHING_FOUND = "Not Found: La sous-ressource demandée n existe pas."
NOTHING_FOUND_BARE = (
    "Client error '404 Not Found' for url 'https://enedis.test/mesure_synchrone_auto/v2/"
    f"courbe_de_charge_consommation?pointId={PDL}'\n"
    "For more information check: https://developer.mozilla.org/en-US/docs/Web/HTTP/Status/404"
)
NOTHING_FOUND_BEFORE_2026 = "no_data_found: no measure found for this usage point"
NOT_COLLECTED = "ADAM-ERR0191: no service subscribed by Jean Dupont for the period"
BEYOND_HISTORY = "ADAM-DC-0016: The start date must be greater than the history deadline."
BROKEN = "Server error '500 Internal Server Error' for url 'https://enedis.test/Not Found'"


def fetching(reason: str, start: str = "2026-09-08", end: str = "2026-09-11") -> str:
    """One range Enedis failed, as the gateway reports it in an `ENEDIS_ERROR`."""
    return f"Failed to fetch {start} to {end}: {reason}"


def remembered(reason: str, start: str = "2026-09-08", end: str = "2026-09-11") -> str:
    """One range the gateway does not ask Enedis for again: it remembers the refusal."""
    return f"{reason} for {start} to {end}"


@pytest.mark.parametrize(
    ("message", "error", "fragment"),
    [
        (fetching(NOTHING_FOUND), NotFoundError, "Enedis holds nothing"),
        (fetching(NOTHING_FOUND_BARE), NotFoundError, "Enedis holds nothing"),
        (fetching(NOTHING_FOUND_BEFORE_2026), NotFoundError, "Enedis holds nothing"),
        (NOTHING_FOUND, NotFoundError, "Enedis holds nothing"),  # a route asked past the cache
        (
            "; ".join(
                [
                    fetching(NOTHING_FOUND, "2026-09-08", "2026-09-09"),
                    fetching(NOTHING_FOUND_BARE, "2026-09-10", "2026-09-11"),
                ]
            ),
            NotFoundError,
            "Enedis holds nothing",
        ),
        (fetching(NOT_COLLECTED), PeriodRefusedError, "ADAM-ERR0191"),
        (remembered(NOT_COLLECTED), PeriodRefusedError, "ADAM-ERR0191"),
        (fetching(BEYOND_HISTORY), PeriodRefusedError, "ADAM-DC-0016"),
        (fetching("ADAM-ERR0125: start before the history"), PeriodRefusedError, "ADAM-ERR0125"),
        (remembered("ADAM-ERR0123"), PeriodRefusedError, "ADAM-ERR0123"),
        (
            "; ".join(
                [
                    remembered(NOT_COLLECTED, "2026-09-08", "2026-09-10"),
                    fetching(NOTHING_FOUND, "2026-09-10", "2026-09-11"),
                ]
            ),
            PeriodRefusedError,
            "ADAM-ERR0191",
        ),
        # One range that failed for another reason, and nothing can be said of the window.
        (fetching(BROKEN), GatewayError, "ENEDIS_ERROR"),
        (
            "; ".join(
                [
                    fetching(NOTHING_FOUND, "2026-09-08", "2026-09-09"),
                    fetching(BROKEN, "2026-09-10", "2026-09-11"),
                ]
            ),
            GatewayError,
            "ENEDIS_ERROR",
        ),
        (
            "; ".join(
                [
                    remembered(NOT_COLLECTED, "2026-09-08", "2026-09-10"),
                    fetching(BROKEN, "2026-09-10", "2026-09-11"),
                ]
            ),
            GatewayError,
            "ENEDIS_ERROR",
        ),
        (fetching("ADAM-ERR0061: Jean Dupont is not authorised"), GatewayError, "ENEDIS_ERROR"),
        ("the usage point was Not Found: ADAM-ERR0191", GatewayError, "ENEDIS_ERROR"),
        ("", GatewayError, "ENEDIS_ERROR"),
    ],
)
def test_an_enedis_answer_the_gateway_relays_as_an_error_is_read_for_what_it_says(
    mock: HttpDouble,
    client: GatewayClient,
    message: str,
    error: type[GatewayError],
    fragment: str,
) -> None:
    """The gateway wraps whatever Enedis answered for the ranges it asked in one
    `ENEDIS_ERROR`. Observed live: every night, until Enedis publishes yesterday's load
    curve, its 404 came back so and was journaled as a failure. Nothing found and a period
    Enedis refuses are answers; only a range that failed otherwise makes it a failure."""
    mock.on(CURVE, json=failed("ENEDIS_ERROR", message))

    with pytest.raises(error, match=fragment) as raised:
        client.load_curve(PDL, C, START, END)

    assert type(raised.value) is error
    assert "Dupont" not in str(raised.value)


def curve_only(database: Path, history_days: int) -> Settings:
    usage_point = {"id": PDL, "consumption": False, "consumption_detail": True, "contract": False}
    return make_settings(database, usage_points=[usage_point], sync={"history_days": history_days})


def test_a_pass_before_enedis_publishes_yesterdays_curve_awaits_it(
    mock: HttpDouble, client: GatewayClient, database: Path, store: Store, clock: FrozenClock
) -> None:
    """Observed live, 2026-12-18 to 24: the passes of 00:08 and 04:08 each journaled a
    failure, `the gateway answered ENEDIS_ERROR`; the one of 08:08 brought the day."""
    run = store.start_run(NOW)
    for age in range(2, 15):
        store.upsert_curve(run, curve_of(PDL, C, TODAY - timedelta(days=age)))
    yesterday = TODAY - timedelta(days=1)
    mock.on("/api/pdl", json=ok([pdl_entry()]))
    mock.on(CURVE, json=failed("ENEDIS_ERROR", fetching(NOTHING_FOUND, str(yesterday), str(TODAY))))

    (outcome,) = run_pass(curve_only(database, 14), client, store, [], clock).outcomes

    assert outcome.ok
    assert outcome.detail == "consent ok, curve_consumption +0 (not published yet)"
    assert backlog(store, PDL, Dataset.CURVE_CONSUMPTION, 14, TODAY) == [yesterday]


def test_a_period_enedis_collected_no_curve_for_is_asked_once(
    mock: HttpDouble, client: GatewayClient, database: Path, store: Store, clock: FrozenClock
) -> None:
    """A load curve is collected from the day its owner asked Enedis for it. The weeks
    before are refused for good: taken as an unknown failure, they were asked again at
    every pass, each one a failure, for as long as they stayed in the history window."""
    run = store.start_run(NOW)
    for age in range(1, 8):
        store.upsert_curve(run, curve_of(PDL, C, TODAY - timedelta(days=age)))
    before = {TODAY - timedelta(days=age) for age in range(8, 22)}
    mock.on("/api/pdl", json=ok([pdl_entry()]))
    mock.on(CURVE, json=failed("ENEDIS_ERROR", remembered(NOT_COLLECTED)))
    settings = curve_only(database, 21)

    (first,) = run_pass(settings, client, store, [], clock).outcomes
    (second,) = run_pass(settings, client, store, [], clock).outcomes

    assert first.ok
    assert second.detail == "nothing to fetch"
    # The week next to the days held is searched by halves for a day Enedis holds, down
    # to its newest day: five calls. The week before it, next to a gap: one.
    assert mock.calls(CURVE) == 5 + 1
    assert store.confirmed_gaps(PDL, Dataset.CURVE_CONSUMPTION, date.min, date.max) == before


@pytest.mark.parametrize(
    ("status", "error", "fragment"),
    [
        (401, AuthError, "client secret"),
        (403, AuthError, "HTTP 403"),
        (422, GatewayError, "HTTP 422"),
        (500, GatewayError, "HTTP 500"),
        (502, GatewayError, "HTTP 502"),
    ],
)
def test_http_statuses_are_typed(
    mock: HttpDouble, client: GatewayClient, status: int, error: type[GatewayError], fragment: str
) -> None:
    mock.on(DAILY, status=status, json={"detail": "Invalid authentication credentials"})
    with pytest.raises(error, match=fragment):
        client.daily(PDL, C, START, END)


def test_the_ecowatt_quota_answers_429_and_blocks_the_account_until_utc_midnight(
    mock: HttpDouble, client: GatewayClient, governor: QuotaGovernor
) -> None:
    mock.on(
        "/api/ecowatt/history",
        status=429,
        json={"detail": "Rate limit exceeded: 50/50 requests today"},
    )
    with pytest.raises(GatewayQuotaSpentError):
        client.ecowatt(START, END)
    assert governor.usage(ACCOUNT_BUCKET).blocked_until == next_utc_midnight(NOW)
    assert governor.usage(RTE_BUCKET).blocked_until is None  # Tempo is not counted upstream


def test_calls_past_the_gateway_cache_share_the_account_budget(
    mock: HttpDouble, store: Store, clock: FrozenClock
) -> None:
    """The 50 daily calls past the gateway's cache are per account: every usage point and Ecowatt
    draw on one budget, while calls it serves from its cache keep their own."""
    governor = QuotaGovernor(store, daily_budget=2, clock=clock)
    mock.on(CURVE, json=ok(measure("W")))
    mock.on(f"/api/enedis/consumption/detail/{OTHER_PDL}", json=ok(measure("W")))
    mock.on(DAILY, json=ok(measure("Wh")))
    with gateway_client(mock, governor, clock) as gateway:
        gateway.load_curve(PDL, C, START, END, use_cache=False)
        gateway.load_curve(OTHER_PDL, C, START, END, use_cache=False)
        with pytest.raises(QuotaExhaustedError, match="account"):
            gateway.ecowatt(START, END)
        gateway.daily(PDL, C, START, END)  # served from the gateway's cache: not counted there
    assert governor.usage(ACCOUNT_BUCKET).used == 2
    assert (governor.usage(PDL).used, governor.usage(OTHER_PDL).used) == (2, 1)


def test_a_spent_quota_past_the_cache_blocks_the_account(
    mock: HttpDouble, client: GatewayClient, governor: QuotaGovernor
) -> None:
    mock.on(CURVE, json=failed("RATE_LIMIT_EXCEEDED", "Daily rate limit exceeded (50/50)."))
    with pytest.raises(GatewayQuotaSpentError):
        client.load_curve(PDL, C, START, END, use_cache=False)
    assert governor.usage(ACCOUNT_BUCKET).blocked_until == next_utc_midnight(NOW)
    assert governor.usage(PDL).blocked_until is None  # its cached calls may still go


def test_the_gateway_messages_stay_out_of_the_logs(
    mock: HttpDouble, client: GatewayClient, caplog: pytest.LogCaptureFixture
) -> None:
    """They may echo personal data; Enedis' own error codes are kept, being useful and safe."""
    caplog.set_level(logging.DEBUG, logger="releve.gateway")
    mock.on(DAILY, json=failed("ENEDIS_ERROR", "ADAM-DC-0008: no consent for Jean Dupont"))
    with pytest.raises(GatewayError):
        client.daily(PDL, C, START, END)
    mock.on(DAILY, json={**failed("PARTIAL_DATA", "Jean Dupont"), "success": True})
    with pytest.raises(GatewayError):
        client.daily(PDL, C, START, END)
    mock.on(DAILY, status=422, json={"detail": "Jean Dupont"})
    with pytest.raises(GatewayError):
        client.daily(PDL, C, START, END)

    assert "Dupont" not in caplog.text
    assert "ADAM-DC-0008" in caplog.text


def test_transport_failures_and_odd_answers_are_typed_and_still_counted(
    mock: HttpDouble, client: GatewayClient, governor: QuotaGovernor
) -> None:
    mock.on(DAILY, error=httpx2.ConnectError("refused"))
    with pytest.raises(GatewayUnreachableError):
        client.daily(PDL, C, START, END)
    mock.on(DAILY, content=b"\xff<html>maintenance")
    with pytest.raises(GatewayError, match="without a JSON body"):
        client.daily(PDL, C, START, END)
    assert governor.usage(PDL).used == 2


# -- customer data ------------------------------------------------------------------------
CONSUMER = {
    "usage_point_id": PDL,
    "contract_start": "2026-02-11T00:00:00+0100",
    "contract_type": "Contrat GRD-F",
    "distribution_tariff": "Tarif BT<=36kVA Moyenne Utilisation",
    "subscribed_power": {"unit": "kVA", "value": "12"},
    "segment": "C5",
}
INJECTION = {
    "usage_point_id": PDL,
    "contract_type": "Contrat GRD-A",
    "segment": "P4",
    "distribution_tariff": "Injection",
}
HOLDER = {
    **CONSUMER,
    "customer": {"customer": {"adress": {"line1": "Ada Lovelace", "line4": "1 rue de la Paix"}}},
    "contact_data": {"email": "a@b.c", "landline": "0102030405", "phone": "0607080910"},
    "person": {"title": "Mme", "lastname": "Lovelace", "firstname": "Ada"},
}


def test_the_contract_is_the_withdrawal_one(mock: HttpDouble, client: GatewayClient) -> None:
    mock.on(
        f"/api/enedis/contract/{PDL}",
        json=ok(
            {
                "situation_contrat": [INJECTION, CONSUMER],
                "synthese_contrat": {
                    "segments": [{"segment": "C5"}],
                    "consumption_last_activation_date": "2018-08-31T00:00:00+0200",
                },
                "comptage": {"relais": {"plageHeuresCreuses": "HC (22H00-6H00)"}},
            }
        ),
    )

    contract = client.contract(PDL)

    assert contract.segment == "C5"
    assert contract.subscribed_power == "12 kVA"
    assert contract.distribution_tariff == "Tarif BT<=36kVA Moyenne Utilisation"
    assert contract.offpeak_hours == "HC (22H00-6H00)"
    assert contract.activated_on == date(2018, 8, 31)


def test_a_contract_without_offpeak_hours_or_of_another_meter(
    mock: HttpDouble, client: GatewayClient
) -> None:
    path = f"/api/enedis/contract/{PDL}"
    mock.on(path, json=ok({"situation_contrat": [CONSUMER], "comptage": None}))
    assert client.contract(PDL).offpeak_hours is None
    other = {**CONSUMER, "usage_point_id": "01234567890124"}
    mock.on(path, json=ok({"situation_contrat": [other]}))
    with pytest.raises(GatewayError, match="not in answer"):
        client.contract(PDL)
    mock.on(path, json=ok({"situation_contrat": []}))
    with pytest.raises(GatewayError, match="unexpected payload"):
        client.contract(PDL)


def test_an_empty_comptage_takes_offpeak_hours_from_the_account(
    mock: HttpDouble, client: GatewayClient
) -> None:
    """The gateway often answers no Enedis `comptage`; the schedule lives on the PDL list."""
    mock.on(
        "/api/pdl",
        json=ok([pdl_entry(offpeak_hours={"default": "22h30-06h30"})]),
    )
    mock.on(
        f"/api/enedis/contract/{PDL}",
        json=ok({"situation_contrat": [CONSUMER], "comptage": None}),
    )

    client.consent(PDL)
    contract = client.contract(PDL)

    assert contract.offpeak_hours == "HC (22H30-6H30)"


def test_a_situation_numbered_otherwise_than_a_usage_point_is_the_one_asked(
    mock: HttpDouble, client: GatewayClient
) -> None:
    """The gateway may fill `usage_point_id` with a 10-digit number that is no PDL."""
    numbered = {"usage_point_id": "0123456789"}
    mock.on(
        f"/api/enedis/contract/{PDL}",
        json=ok({"situation_contrat": [{**CONSUMER, **numbered}], "comptage": None}),
    )
    mock.on(f"/api/enedis/customer/{PDL}", json=ok([{**HOLDER, **numbered}]))

    assert client.contract(PDL).segment == "C5"
    assert client.identity(PDL).lastname == "Lovelace"


def test_identity_contact_and_address(mock: HttpDouble, client: GatewayClient) -> None:
    mock.on(f"/api/enedis/customer/{PDL}", json=ok([HOLDER]))
    mock.on(f"/api/enedis/contact/{PDL}", json=ok([HOLDER]))
    mock.on(
        f"/api/enedis/address/{PDL}",
        json=ok(
            {
                "address": {
                    "number_street_name": "1 RUE DE LA PAIX",
                    "postal_code_city": "75002 PARIS",
                    "insee_code": "75102",
                }
            }
        ),
    )

    identity = client.identity(PDL)
    contact = client.contact(PDL)
    address = client.addresses(PDL)

    assert (identity.title, identity.firstname, identity.lastname) == ("Mme", "Ada", "Lovelace")
    assert (contact.phone, contact.email) == ("0607080910", "a@b.c")
    assert (address.street, address.postal_code, address.city, address.insee_code) == (
        "1 RUE DE LA PAIX",
        "75002",
        "PARIS",
        "75102",
    )


@pytest.mark.parametrize(
    ("raw", "postal_code", "city"),
    [
        ("75002 PARIS", "75002", "PARIS"),
        (" 59199  BRUILLE ST AMAND ", "59199", "BRUILLE ST AMAND"),
        ("PARIS", None, "PARIS"),
        ("7500 PARIS", None, "7500 PARIS"),
        ("75002", None, "75002"),
        (None, None, None),
    ],
)
def test_the_postcode_is_split_from_the_city_when_it_leads(
    mock: HttpDouble,
    client: GatewayClient,
    raw: str | None,
    postal_code: str | None,
    city: str | None,
) -> None:
    mock.on(f"/api/enedis/address/{PDL}", json=ok({"address": {"postal_code_city": raw}}))
    address = client.addresses(PDL)
    assert (address.postal_code, address.city) == (postal_code, city)


def test_a_landline_stands_in_for_a_missing_phone(mock: HttpDouble, client: GatewayClient) -> None:
    holder = {**HOLDER, "contact_data": {"landline": "0102030405"}}
    mock.on(f"/api/enedis/contact/{PDL}", json=ok([holder]))
    assert client.contact(PDL).phone == "0102030405"


# -- grid signals -------------------------------------------------------------------------
def test_tempo_days_are_asked_a_day_early_and_kept_to_the_range(
    mock: HttpDouble, client: GatewayClient, governor: QuotaGovernor
) -> None:
    """The gateway serves the days after `start_date` up to `end_date`."""
    mock.on(
        "/api/tempo/days",
        json=ok(
            [
                {"date": "2026-09-07", "color": "RED"},
                {"date": "2026-09-08", "color": "BLUE"},
                {"date": "2026-09-10", "color": "white"},
                {"date": "2026-09-11", "color": "BLUE"},
            ]
        ),
    )

    days = client.tempo(START, END)

    assert [(d.day, d.color) for d in days] == [
        (date(2026, 9, 8), "BLUE"),
        (date(2026, 9, 10), "WHITE"),
    ]
    params = mock.requests[-1].url.params
    assert (params["start_date"], params["end_date"]) == ("2026-09-07", "2026-09-11")
    assert governor.usage(RTE_BUCKET).used == 1


def test_ecowatt_signals_are_dated_in_paris(mock: HttpDouble, client: GatewayClient) -> None:
    def signal(periode: str, level: int, first: int = 0, last: int = 23) -> dict[str, Any]:
        values = [0] * 24
        for hour in range(first, last + 1):
            values[hour] = level
        return {
            "periode": periode,
            "dvalue": level,
            "message": f"level {level}",
            "values": values,
            "hdebut": first,
            "hfin": last,
        }

    mock.on(
        "/api/ecowatt/history",
        json=[
            signal("2026-09-06T22:00:00", 3),  # 2026-09-07: before the range
            signal("2026-09-07T22:00:00", 1),  # 2026-09-08
            signal("2026-09-08T22:00:00", 2, first=6, last=7),  # 2026-09-09
        ],
    )

    forecast = client.ecowatt(START, END)

    assert [(d.day, d.level, d.message) for d in forecast.days] == [
        (date(2026, 9, 8), 1, "level 1"),
        (date(2026, 9, 9), 2, "level 2"),
    ]
    assert len(forecast.hours) == 24 + 2
    assert forecast.hours[0].at == datetime(2026, 9, 7, 22, 0, tzinfo=UTC)
    assert [(h.at.hour, h.level) for h in forecast.hours[-2:]] == [(4, 2), (5, 2)]
    params = mock.requests[-1].url.params
    assert (params["start_date"], params["end_date"]) == ("2026-09-07", "2026-09-11")


def test_ecowatt_hours_on_the_march_switch_skip_the_missing_hour(
    mock: HttpDouble, client: GatewayClient
) -> None:
    day = {
        "periode": "2026-03-28T23:00:00",
        "dvalue": 1,
        "message": "",
        "values": [1] * 24,
        "hdebut": 0,
        "hfin": 23,
    }
    mock.on("/api/ecowatt/history", json=[day])

    forecast = client.ecowatt(date(2026, 3, 29), date(2026, 3, 30))

    assert len(forecast.hours) == 23
    assert len({hour.at for hour in forecast.hours}) == 23


@pytest.mark.parametrize(
    "answer",
    [
        {"x": 1},
        [1],
        [{"periode": "x", "dvalue": 1, "values": []}],
        [{"periode": "2026-09-07T22:00:00"}],
    ],
)
def test_bad_ecowatt_answers(mock: HttpDouble, client: GatewayClient, answer: object) -> None:
    mock.on("/api/ecowatt/history", json=answer)
    with pytest.raises(GatewayError, match="unexpected payload"):
        client.ecowatt(START, END)


def test_the_tempo_season_is_counted_from_its_days(mock: HttpDouble, client: GatewayClient) -> None:
    """NOW is 2026-09-12: the 2026/2027 season began on 1 September (365 days)."""
    colors = {date(2026, 9, 1) + timedelta(days=n): "BLUE" for n in range(12)}
    colors[date(2026, 9, 5)] = "WHITE"
    colors[date(2026, 9, 13)] = "RED"  # tomorrow, published
    mock.on(
        "/api/tempo/days",
        json=ok(
            [{"date": "2026-08-31", "color": "RED"}]
            + [{"date": str(day), "color": color} for day, color in sorted(colors.items())]
        ),
    )

    season = client.tempo_season()

    assert season.days_left == {TempoColor.BLUE: 300 - 11, TempoColor.WHITE: 42, TempoColor.RED: 21}
    params = mock.requests[-1].url.params
    assert (params["start_date"], params["end_date"]) == ("2026-08-31", "2026-09-13")


def test_tempo_prices_are_edf_regulated_ones(mock: HttpDouble, client: GatewayClient) -> None:
    mock.on(
        "/api/energy/providers",
        json=ok([{"id": "other-id", "name": "TotalEnergies"}, {"id": "edf-id", "name": "EDF"}]),
    )
    tempo = {
        f"tempo_{color}_{period}": price
        for color, period, price in (
            ("blue", "hc", "0.12960"),
            ("blue", "hp", "0.16090"),
            ("white", "hc", "0.14860"),
            ("white", "hp", "0.17300"),
            ("red", "hc", "0.15680"),
            ("red", "hp", "0.64680"),
        )
    }
    stale = dict.fromkeys(tempo, "9.99999")
    mock.on(
        "/api/energy/offers",
        json=ok(
            # As the gateway lists them: EDF's regulated Tempo option is named "Tempo";
            # "Tarif Bleu" names its Base and HC/HP options. An ended grid may linger.
            [
                {"name": "Zen Week-End", "offer_type": "BASE", "power_kva": 6},
                {"name": "Tarif Bleu", "offer_type": "HC_HP", "power_kva": 6},
                offer("Tempo", "2026-01-31T23:00:00+00:00", "2026-07-31T22:00:00+00:00", stale),
                offer("Tempo", "2025-07-31T22:00:00+00:00", None, stale, is_active=False),
                offer("Tempo", "2026-07-31T22:00:00+00:00", None, tempo),
                offer("Tempo", "2026-10-31T23:00:00+00:00", None, stale),  # not yet in force
            ]
        ),
    )

    prices = {(p.color, p.period): p.euros_per_kwh for p in client.tempo_prices()}

    assert len(prices) == 6
    assert prices[TempoColor.RED, Period.PEAK] == Decimal("0.64680")
    assert prices[TempoColor.BLUE, Period.OFFPEAK] == Decimal("0.12960")
    assert mock.requests[-1].url.params["provider_id"] == "edf-id"


TEMPO_PRICE_KEYS = [
    f"tempo_{color}_{period}" for color in ("blue", "white", "red") for period in ("hc", "hp")
]


def offer(
    name: str, valid_from: str, valid_to: str | None, prices: dict[str, str], **extra: object
) -> dict[str, Any]:
    return {
        "name": name,
        "offer_type": "TEMPO",
        "power_kva": 6,
        "is_active": True,
        "valid_from": valid_from,
        "valid_to": valid_to,
        **prices,
        **extra,
    }


@pytest.mark.parametrize("inactive", [False, 0, "false", "0"])
def test_an_offer_inactive_in_any_spelling_is_never_taken(
    mock: HttpDouble, client: GatewayClient, inactive: object
) -> None:
    """The gateway's flags may come as JSON, 0/1 or text, as elsewhere in its answers."""
    mock.on("/api/energy/providers", json=ok([{"id": "edf-id", "name": "EDF"}]))
    current = dict.fromkeys(TEMPO_PRICE_KEYS, "0.10000")
    newer = dict.fromkeys(TEMPO_PRICE_KEYS, "9.99999")
    mock.on(
        "/api/energy/offers",
        json=ok(
            [
                offer("Tempo", "2026-07-31T22:00:00+00:00", None, current, is_active="1"),
                offer("Tempo", "2026-08-31T22:00:00+00:00", None, newer, is_active=inactive),
            ]
        ),
    )

    assert {price.euros_per_kwh for price in client.tempo_prices()} == {Decimal("0.10000")}


def test_tempo_prices_without_edf_or_its_offer_are_gateway_errors(
    mock: HttpDouble, client: GatewayClient
) -> None:
    mock.on("/api/energy/providers", json=ok([{"id": "x", "name": "Other"}]))
    with pytest.raises(GatewayError, match="EDF"):
        client.tempo_prices()
    mock.on("/api/energy/providers", json=ok([{"id": "edf-id", "name": "EDF"}]))
    mock.on("/api/energy/offers", json=ok([{"name": "Tarif Bleu", "offer_type": "BASE"}]))
    with pytest.raises(GatewayError, match="Tempo"):
        client.tempo_prices()
    ended = offer("Tempo", "2025-07-31T22:00:00+00:00", "2026-07-31T22:00:00+00:00", {})
    mock.on("/api/energy/offers", json=ok([ended]))
    with pytest.raises(GatewayError, match="no Tempo offer of EDF in force"):
        client.tempo_prices()
    mock.on(
        "/api/energy/offers",
        json=ok([offer("Tempo", "2026-07-31T22:00:00+00:00", None, {"tempo_red_hp": "cheap"})]),
    )
    with pytest.raises(GatewayError, match="unexpected payload"):
        client.tempo_prices()
    for price in ("NaN", "Infinity"):
        prices = dict.fromkeys(TEMPO_PRICE_KEYS, "0.10000") | {"tempo_red_hp": price}
        mock.on(
            "/api/energy/offers",
            json=ok([offer("Tempo", "2026-07-31T22:00:00+00:00", None, prices)]),
        )
        with pytest.raises(GatewayError, match="bad price"):
            client.tempo_prices()
    mock.on("/api/energy/offers", json=ok({"offers": []}))
    with pytest.raises(GatewayError, match="expected a list of offers"):
        client.tempo_prices()


# -- remote cache -------------------------------------------------------------------------
def test_the_whole_cache_of_a_usage_point_can_be_deleted(
    mock: HttpDouble, client: GatewayClient, governor: QuotaGovernor
) -> None:
    path = f"/api/enedis/cache/{PDL}"
    mock.on(path, method="DELETE", json=ok({"success": True, "deleted_keys": 3}))

    client.delete_cache(PDL)

    assert mock.calls(path, method="DELETE") == 1
    assert governor.usage(PDL).used == 1

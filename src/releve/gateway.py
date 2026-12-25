"""The MyElectricalData gateway client (www.v2.myelectricaldata.fr).

The only module that speaks HTTP and JSON with the gateway. Every call passes the
quota governor first; every answer is parsed here into domain types or rejected
with a typed error; an upstream throttle becomes a persisted block, never a retry.

This is the gateway's second generation, with its own accounts and its own Enedis
consent. The first one (www.myelectricaldata.fr, *V1*) served no Enedis data after
2026-11-25, when Enedis retired the APIs it relayed, and has closed since: its
address serves this one. releve read it up to 0.6.

How the gateway works, read in its source (releases 2.35.2 and 2.64.2):

* the token is the account's client secret, sent as a Bearer token;
* answers are wrapped, `{"success", "data", "error": {"code", "message",
  "retry_at", "reason"}}`, and most failures come back as HTTP 200 with
  `success: false`; `success: true` with an error is a partial answer;
* `X-MED-Format: 2026` asks for Enedis' 2026 shapes: values are text,
  `grandeur[].points[]` of `{"v", "d"}`; ranges are [start, end);
* load-curve points are stamped at their interval START: the gateway moved
  Enedis' END back by the step (`p`), in wall-clock time. They are moved forward
  again here, which gives back Enedis' own stamps — and the hour repeated in
  October is told apart there (`_curve_points`);
* there is no consent endpoint: the account's PDL list says whether the usage
  point may be read; a consent Enedis stopped honouring shows on the first
  metering call (`ENEDIS_ACCESS_DENIED`);
* quotas are per account and per UTC day: 50 calls past the gateway's cache
  (Ecowatt always is), 1000 served from it. A call past the cache also counts in
  the governor's `account` bucket, shared by every usage point. Tempo, prices,
  the PDL list and cache deletion are not counted upstream — they still pass
  the governor;
* whatever Enedis answered for the ranges the gateway asked it comes back as
  one `ENEDIS_ERROR`, told apart by its message alone: Enedis' 404 for a range
  it has nothing for — every night, until it publishes yesterday's load
  curve — and its refusal of a period are answers (`NotFoundError`,
  `PeriodRefusedError`); anything else is a failure, asked again;
* the gateway's messages stay out of errors, the journal and logs: they may
  echo personal data. Only its codes, and Enedis' (`ADAM-…`), are repeated.

Endpoints used:
    GET    /pdl
    GET    /enedis/contract|customer|contact|address/{pdl}?use_cache=
    GET    /enedis/{consumption,production}/daily/{pdl}?start=&end=&use_cache=
    GET    /enedis/{consumption,production}/detail/{pdl}?start=&end=&use_cache=
    GET    /enedis/power/{pdl}?start=&end=&use_cache=
    GET    /tempo/days?start_date=&end_date=
    GET    /ecowatt/history?start_date=&end_date=
    GET    /energy/providers
    GET    /energy/offers?provider_id=
    DELETE /enedis/cache/{pdl}
"""

from __future__ import annotations

import logging
import re
from collections.abc import Callable, Iterator
from dataclasses import replace
from datetime import UTC, date, datetime, time, timedelta
from decimal import Decimal, InvalidOperation
from types import TracebackType
from typing import Any, Protocol, Self

import httpx2

from releve.clock import PARIS, Clock, format_paris, next_utc_midnight, paris_today, utc_now
from releve.config import GatewaySettings
from releve.domain import (
    Address,
    Consent,
    Contact,
    Contract,
    DailyEnergy,
    Direction,
    EcowattDay,
    EcowattForecast,
    EcowattHour,
    Identity,
    LoadCurvePoint,
    Period,
    PowerPeak,
    TempoColor,
    TempoDay,
    TempoPrice,
    TempoSeason,
)
from releve.errors import (
    AuthError,
    GatewayError,
    GatewayQuotaSpentError,
    GatewayUnreachableError,
    NotFoundError,
    PeriodRefusedError,
    ThrottledError,
    WindowRejectedError,
)
from releve.quota import ACCOUNT_BUCKET, RTE_BUCKET, QuotaGovernor
from releve.tariffs import OffpeakHours

log = logging.getLogger(__name__)

_THROTTLE_FALLBACK = timedelta(hours=1)
ONE_DAY = timedelta(days=1)
# An error code worth repeating: the gateway's own codes are short and upper-case.
_SAFE_CODE = re.compile(r"[A-Z][A-Z0-9_-]{1,39}")
# A period that starts too early: before the meter's activation for Enedis, beyond the
# history Enedis keeps for the gateway. The days of the window after that are refused too.
_PERIOD_CODES = frozenset({"ADAM-ERR0123", "DATE_TOO_OLD"})
# A request the gateway finds malformed.
_WINDOW_CODES = frozenset({"INVALID_DATE", "INVALID_DATE_FORMAT", "INVALID_DATE_RANGE"})
# What Enedis answered for one range of an `ENEDIS_ERROR`, read at the start of its reason.
# A period it refuses: before the meter's activation, no load curve collected then, beyond
# the history it keeps (one refusal under two codes).
_PERIOD_REFUSED = re.compile(r"ADAM-(?:ERR0123|ERR0191|DC-0016|ERR0125)\b")
# Its 404 for a range it has nothing for: its own body (observed live), the code of the
# APIs it retired, httpx's wording when the body cannot be read.
_NOTHING_FOUND = re.compile(r"Not Found:|no_data_found:|Client error '404 Not Found'")
_ASKED_ENEDIS = re.compile(r"\AFailed to fetch \d{4}-\d{2}-\d{2} to \d{4}-\d{2}-\d{2}: ")
_ENEDIS_CODE = re.compile(r"ADAM-[A-Z]{2,4}-?\d{3,5}")
_STEP = re.compile(r"PT(\d{1,3})([HM])")
# A Tempo season runs from 1 September to 31 August: 22 red days, 43 white, the rest blue.
_SEASON_START_MONTH = 9
_TEMPO_DAYS = {TempoColor.RED: 22, TempoColor.WHITE: 43}
_EDF = "EDF"
_PDL_DIGITS = 14
_EPOCH = datetime(1970, 1, 1, tzinfo=UTC)
_TEMPO_PRICE_KEYS = {
    ("blue", "hc"): (TempoColor.BLUE, Period.OFFPEAK),
    ("blue", "hp"): (TempoColor.BLUE, Period.PEAK),
    ("white", "hc"): (TempoColor.WHITE, Period.OFFPEAK),
    ("white", "hp"): (TempoColor.WHITE, Period.PEAK),
    ("red", "hc"): (TempoColor.RED, Period.OFFPEAK),
    ("red", "hp"): (TempoColor.RED, Period.PEAK),
}


class Gateway(Protocol):
    """What the sync pass needs from the gateway."""

    def consent(self, usage_point: str) -> Consent: ...

    def contract(self, usage_point: str) -> Contract: ...

    def identity(self, usage_point: str) -> Identity: ...

    def contact(self, usage_point: str) -> Contact: ...

    def addresses(self, usage_point: str) -> Address: ...

    def daily(
        self, usage_point: str, direction: Direction, start: date, end: date
    ) -> list[DailyEnergy]: ...

    def load_curve(
        self,
        usage_point: str,
        direction: Direction,
        start: date,
        end: date,
        *,
        use_cache: bool = True,
    ) -> list[LoadCurvePoint]: ...

    def max_power(self, usage_point: str, start: date, end: date) -> list[PowerPeak]: ...

    def tempo(self, start: date, end: date) -> list[TempoDay]: ...

    def ecowatt(self, start: date, end: date) -> EcowattForecast: ...

    def tempo_prices(self) -> list[TempoPrice]: ...

    def tempo_season(self) -> TempoSeason: ...

    def delete_cache(self, usage_point: str) -> None: ...


class GatewayClient:
    def __init__(
        self,
        settings: GatewaySettings,
        governor: QuotaGovernor,
        *,
        clock: Clock = utc_now,
        transport: httpx2.BaseTransport | None = None,
    ) -> None:
        self._settings = settings
        self._governor = governor
        self._clock = clock
        # Off-peak hours the account holds per usage point (from GET /pdl): Enedis'
        # contract often has an empty `comptage`, so the schedule lives here.
        self._pdl_offpeak: dict[str, Any] = {}
        self._http = httpx2.Client(
            base_url=settings.base_url,
            headers={
                "Authorization": f"Bearer {settings.token.get_secret_value()}",
                "X-MED-Format": "2026",
            },
            timeout=settings.timeout_seconds,
            transport=transport,
        )

    def __enter__(self) -> Self:
        return self

    def __exit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        traceback: TracebackType | None,
    ) -> None:
        self.close()

    def close(self) -> None:
        self._http.close()

    # -- endpoints ----------------------------------------------------------------------
    def consent(self, usage_point: str) -> Consent:
        """Whether the account holds the usage point, active: all the gateway tells of it."""
        payload = self._get(usage_point, "pdl", "/pdl")
        self._remember_pdl_offpeak(payload)
        return parse_consent(payload, usage_point, "/pdl")

    def contract(self, usage_point: str) -> Contract:
        path = f"/enedis/contract/{usage_point}"
        payload = self._get(usage_point, "contract", path, cacheable=True)
        contract = parse_contract(payload, usage_point, path)
        if contract.offpeak_hours is not None:
            return contract
        # Enedis left `comptage` empty: use the schedule the account holds for this PDL.
        schedule = OffpeakHours.from_account(self._pdl_offpeak.get(usage_point))
        if schedule is None:
            return contract
        return replace(contract, offpeak_hours=schedule.as_stored())

    def _remember_pdl_offpeak(self, payload: Any) -> None:
        if not isinstance(payload, list):
            return
        for item in payload:
            if not isinstance(item, dict):
                continue
            usage_point = str(item.get("usage_point_id") or "")
            if usage_point:
                self._pdl_offpeak[usage_point] = item.get("offpeak_hours")

    def identity(self, usage_point: str) -> Identity:
        path = f"/enedis/customer/{usage_point}"
        holder = _holder(
            self._get(usage_point, "customer", path, cacheable=True), usage_point, path
        )
        person = holder.get("person")
        if not isinstance(person, dict):
            person = {}
        return Identity(
            usage_point,
            title=_optional_text(person.get("title")),
            firstname=_optional_text(person.get("firstname")),
            lastname=_optional_text(person.get("lastname")),
        )

    def contact(self, usage_point: str) -> Contact:
        path = f"/enedis/contact/{usage_point}"
        holder = _holder(self._get(usage_point, "contact", path, cacheable=True), usage_point, path)
        data = holder.get("contact_data")
        if not isinstance(data, dict):
            data = {}
        return Contact(
            usage_point,
            phone=_optional_text(data.get("phone") or data.get("landline")),
            email=_optional_text(data.get("email")),
        )

    def addresses(self, usage_point: str) -> Address:
        path = f"/enedis/address/{usage_point}"
        payload = self._get(usage_point, "address", path, cacheable=True)
        return parse_address(payload, usage_point, path)

    def daily(
        self, usage_point: str, direction: Direction, start: date, end: date
    ) -> list[DailyEnergy]:
        path = f"/enedis/{direction}/daily/{usage_point}"
        payload = self._get(
            usage_point, f"{direction}_daily", path, _range(start, end), cacheable=True
        )
        return [
            DailyEnergy(usage_point, direction, _parse(date.fromisoformat, d[:10], path, "date"), v)
            for d, v, _ in _points(payload, "Wh", path)
        ]

    def load_curve(
        self,
        usage_point: str,
        direction: Direction,
        start: date,
        end: date,
        *,
        use_cache: bool = True,
    ) -> list[LoadCurvePoint]:
        """The load curve of the Paris days [start, end) — at most 7 days per call.

        `use_cache=False` bypasses the gateway's cache: it serves a day older than
        two days as it first cached it, even partial.
        """
        path = f"/enedis/{direction}/detail/{usage_point}"
        payload = self._get(
            usage_point, f"{direction}_detail", path, _range(start, end), cacheable=use_cache
        )
        ends = _interval_ends(_points(payload, "W", path), path)
        return _curve_points(ends, usage_point, direction, path)

    def max_power(self, usage_point: str, start: date, end: date) -> list[PowerPeak]:
        path = f"/enedis/power/{usage_point}"
        payload = self._get(usage_point, "power", path, _range(start, end), cacheable=True)
        return [
            _power_peak(usage_point, raw, value, path)
            for raw, value, _ in _points(payload, "VA", path)
        ]

    def tempo(self, start: date, end: date) -> list[TempoDay]:
        """The Tempo colors of the Paris days [start, end).

        The gateway serves the days after `start_date` up to `end_date`: asked from
        the day before, and kept to the range whatever it serves.
        """
        days = self._tempo_days(start - ONE_DAY, end)
        return [day for day in days if start <= day.day < end]

    def ecowatt(self, start: date, end: date) -> EcowattForecast:
        """The Ecowatt signals of the Paris days [start, end).

        `/ecowatt/forecast` leaves today out; `/ecowatt/history` serves the days
        after `start_date` up to `end_date`, like Tempo. Both count against the 50
        daily calls past the gateway's cache.
        """
        path = "/ecowatt/history"
        params = {"start_date": str(start - ONE_DAY), "end_date": str(end)}
        payload = self._get(RTE_BUCKET, "ecowatt_history", path, params, past_cache=True)
        return parse_ecowatt(payload, start, end, path)

    def tempo_prices(self) -> list[TempoPrice]:
        """EDF's regulated Tempo prices in force, per kWh, taxes included."""
        path = "/energy/providers"
        providers = self._get(RTE_BUCKET, "energy_providers", path)
        provider = _provider_id(providers, _EDF, path)
        path = "/energy/offers"
        offers = self._get(RTE_BUCKET, "energy_offers", path, {"provider_id": provider})
        return parse_tempo_prices(offers, path, self._clock())

    def tempo_season(self) -> TempoSeason:
        """The days of each color left in the season, counted from its colored days."""
        today = paris_today(self._clock())
        first = _season_start(today)
        days = self._tempo_days(first - ONE_DAY, today + ONE_DAY)
        return count_tempo_season([day for day in days if day.day >= first], first)

    def delete_cache(self, usage_point: str) -> None:
        """Delete the gateway's cache of the usage point: all of it, the one thing it deletes."""
        self._request("DELETE", usage_point, "delete_cache", f"/enedis/cache/{usage_point}")

    # -- plumbing -----------------------------------------------------------------------
    def _tempo_days(self, after: date, until: date) -> list[TempoDay]:
        path = "/tempo/days"
        params = {"start_date": str(after), "end_date": str(until)}
        return parse_tempo(self._get(RTE_BUCKET, "tempo_days", path, params), path)

    def _get(
        self,
        bucket: str,
        endpoint: str,
        path: str,
        params: dict[str, str] | None = None,
        *,
        cacheable: bool | None = None,
        past_cache: bool = False,
    ) -> Any:
        """GET, with `use_cache` for a metering route (`cacheable` set).

        A call past the gateway's cache — a metering one without `use_cache`, or
        Ecowatt (`past_cache`) — also counts in the account's bucket.
        """
        query = dict(params or {})
        if cacheable is not None:
            use_cache = cacheable and self._settings.prefer_cache
            query["use_cache"] = "true" if use_cache else "false"
            past_cache = past_cache or not use_cache
        shared = ACCOUNT_BUCKET if past_cache else None
        return self._request("GET", bucket, endpoint, path, query, shared=shared)

    def _request(
        self,
        method: str,
        bucket: str,
        endpoint: str,
        path: str,
        params: dict[str, str] | None = None,
        *,
        shared: str | None = None,
    ) -> Any:
        call_id = self._governor.reserve(bucket, endpoint, shared=shared)
        try:
            response = self._http.request(method, path, params=params)
        except httpx2.HTTPError as exc:
            self._governor.settle(call_id, None)
            raise GatewayUnreachableError(
                f"{endpoint}: no answer from the gateway ({exc})"
            ) from exc
        self._governor.settle(call_id, response.status_code)
        return self._interpret(bucket, endpoint, response, quota=shared or bucket)

    def _interpret(
        self, bucket: str, endpoint: str, response: httpx2.Response, *, quota: str
    ) -> Any:
        """The answer's data, or its typed error. A spent quota blocks `quota`: the
        account's bucket for a call past the gateway's cache, else the call's own."""
        status = response.status_code
        if status in (401, 403):
            raise AuthError(
                f"{endpoint}: the gateway refused the client secret (HTTP {status}); "
                "it takes the client secret of an account on www.v2.myelectricaldata.fr — "
                "a token of the historical gateway is refused"
            )
        if status == 429:  # only Ecowatt answers so: the account's 50 daily calls are spent
            raise self._quota_spent(quota, endpoint)
        if status != 200:
            # The body stays out of errors and logs alike: it may echo personal data.
            raise GatewayError(f"{endpoint}: unexpected HTTP {status}")
        try:
            payload = response.json()
        except ValueError as exc:  # not JSON, or not even UTF-8 (a maintenance page)
            raise GatewayError(f"{endpoint}: HTTP 200 without a JSON body") from exc
        if not isinstance(payload, dict) or "success" not in payload:
            return payload  # /ecowatt/history answers a bare list
        raw_error = payload.get("error")
        error = raw_error if isinstance(raw_error, dict) else None
        if payload["success"] is True and error is None:
            return payload.get("data")
        if payload["success"] is True:
            raise self._partial(bucket, endpoint, error or {})
        raise self._failure(bucket, endpoint, error or {}, quota=quota)

    def _partial(self, bucket: str, endpoint: str, error: dict[str, Any]) -> GatewayError:
        """A partial answer is never taken whole: its missing days would turn into gaps."""
        retry_at = _retry_at(error)
        if retry_at is not None:
            return self._throttled(bucket, endpoint, retry_at)
        log.debug("%s: partial answer%s", endpoint, _enedis_codes(error))
        return GatewayError(f"{endpoint}: partial answer ({_code(error)}); asked again next pass")

    def _failure(
        self, bucket: str, endpoint: str, error: dict[str, Any], *, quota: str
    ) -> GatewayError:
        """The typed error of a failed answer, after blocking a bucket if it must wait."""
        code = _code(error)
        # The message stays out of errors and logs alike: it may echo personal data.
        log.debug("%s: %s%s", endpoint, code, _enedis_codes(error))
        if code == "ENEDIS_ERROR":
            return _relayed(endpoint, str(error.get("message") or ""))
        if code == "RATE_LIMIT_EXCEEDED":
            return self._quota_spent(quota, endpoint)
        if code == "ENEDIS_RATE_LIMITED":
            return self._throttled(bucket, endpoint, _retry_at(error))
        if code == "ACCESS_DENIED":
            return AuthError(
                f"{endpoint}: the usage point is not on this gateway account, or is inactive"
            )
        if code == "ENEDIS_ACCESS_DENIED":
            return AuthError(
                f"{endpoint}: Enedis denied access to the usage point — renew its consent "
                "on the gateway"
            )
        if code == "NO_DATA":
            return NotFoundError(f"{endpoint}: the gateway holds nothing for it (NO_DATA)")
        if code in _PERIOD_CODES:
            return PeriodRefusedError(f"{endpoint}: the gateway refused the window ({code})")
        if code in _WINDOW_CODES:
            return WindowRejectedError(f"{endpoint}: the gateway refused the window ({code})")
        if code == "ENEDIS_UNAVAILABLE":
            return GatewayError(f"{endpoint}: Enedis is unavailable (ENEDIS_UNAVAILABLE)")
        return GatewayError(f"{endpoint}: the gateway answered {code}")

    def _throttled(self, bucket: str, endpoint: str, retry_at: datetime | None) -> ThrottledError:
        until = retry_at or self._clock() + _THROTTLE_FALLBACK
        self._governor.block(bucket, until, f"throttled upstream on {endpoint}")
        return ThrottledError(
            f"{endpoint}: throttled upstream until {format_paris(until)} (Paris)", until
        )

    def _quota_spent(self, bucket: str, endpoint: str) -> GatewayQuotaSpentError:
        until = next_utc_midnight(self._clock())
        self._governor.block(bucket, until, "the gateway's daily quota is spent")
        return GatewayQuotaSpentError(f"{endpoint}: the gateway's daily quota is spent", until)


def _relayed(endpoint: str, message: str) -> GatewayError:
    """The typed error of an `ENEDIS_ERROR`: what Enedis answered, if every range got an answer.

    The gateway names each range Enedis failed, `; ` between them: `Failed to fetch
    <start> to <end>: <reason>` when it asked, `<reason> for <start> to <end>` for a
    refusal it remembers. A period Enedis refuses and a range it has nothing for are
    answers — observed live: its 404 every night, until yesterday's load curve is
    published. One range that failed any other way, and the window is to ask again.
    """
    reasons = [_ASKED_ENEDIS.sub("", part) for part in message.split("; ")]
    refused = [_PERIOD_REFUSED.match(reason) for reason in reasons]
    if not all(
        refusal or _NOTHING_FOUND.match(reason)
        for refusal, reason in zip(refused, reasons, strict=True)
    ):
        return GatewayError(f"{endpoint}: the gateway answered ENEDIS_ERROR")
    refusal = next(filter(None, refused), None)
    if refusal is not None:
        return PeriodRefusedError(f"{endpoint}: Enedis refused the window ({refusal.group()})")
    return NotFoundError(f"{endpoint}: Enedis holds nothing for it (404)")


def _enedis_codes(error: dict[str, Any]) -> str:
    """Enedis' error codes in a gateway message (`ADAM-DC-0008`): the rest may be personal."""
    codes = sorted(set(_ENEDIS_CODE.findall(str(error.get("message") or ""))))
    return f" ({', '.join(codes)})" if codes else ""


def _retry_at(error: dict[str, Any]) -> datetime | None:
    """The gateway's `retry_at`, if readable: a throttle without one gets the fallback."""
    try:
        return _optional_datetime(error.get("retry_at"), "retry_at", "retry_at")
    except GatewayError:
        return None


def _code(error: dict[str, Any]) -> str:
    code = error.get("code")
    return code if isinstance(code, str) and _SAFE_CODE.fullmatch(code) else "an error"


def _range(start: date, end: date) -> dict[str, str]:
    return {"start": str(start), "end": str(end)}


def _points(payload: Any, unit: str, path: str) -> Iterator[tuple[str, int, dict[str, Any]]]:
    """(date, whole value, point) of each point of an Enedis 2026 measure in `unit`."""
    grandeurs = payload.get("grandeur") if isinstance(payload, dict) else None
    if not isinstance(grandeurs, list) or not grandeurs:
        raise GatewayError(f"unexpected payload on {path}: no grandeur")
    for grandeur in grandeurs:
        if not isinstance(grandeur, dict) or not isinstance(grandeur.get("points"), list):
            raise GatewayError(f"unexpected payload on {path}: a grandeur without points")
        if grandeur.get("unite", unit) != unit:
            raise GatewayError(
                f"unexpected payload on {path}: unit {grandeur.get('unite')!r}, not {unit!r}"
            )
        for point in grandeur["points"]:
            if not isinstance(point, dict) or not isinstance(point.get("d"), str):
                raise GatewayError(f"unexpected payload on {path}: a point without a text date")
            yield point["d"], _whole_number(point.get("v"), path), point


def _interval_ends(
    points: Iterator[tuple[str, int, dict[str, Any]]], path: str
) -> Iterator[tuple[datetime, int]]:
    """Each reading with the END of its interval, in Paris wall-clock time, as Enedis stamps it.

    The gateway moved each point carrying a step back by it, on the naive
    wall-clock time; moving it forward the same way restores Enedis' stamp. A
    point without a step was not moved.
    """
    for raw, value, point in points:
        wall = _parse(datetime.fromisoformat, raw, path, "timestamp")
        if wall.tzinfo is not None:
            raise GatewayError(f"unexpected payload on {path}: timestamp carries an offset")
        if point.get("p") is not None:
            wall += _step(point["p"], path)
        yield wall, value


def _curve_points(
    ends: Iterator[tuple[datetime, int]], usage_point: str, direction: Direction, path: str
) -> list[LoadCurvePoint]:
    """Load-curve points with their interval ENDS made unambiguous.

    The ends are Paris wall-clock times, so the hour repeated at the October
    fall-back appears twice: the second occurrence of a wall-clock time is the
    later instant (`fold=1`). Should an answer still map two readings onto one
    instant, the last one wins, loudly.
    """
    points: dict[datetime, LoadCurvePoint] = {}
    seen: set[datetime] = set()
    for wall, value in ends:
        end = wall.replace(tzinfo=PARIS, fold=int(wall in seen)).astimezone(UTC)
        seen.add(wall)
        if end in points:
            log.warning("%s: two readings end at %s; keeping the last", path, end.isoformat())
        points[end] = LoadCurvePoint(usage_point, direction, end, value)
    return sorted(points.values(), key=lambda point: point.end)


def _power_peak(usage_point: str, raw: str, value: int, path: str) -> PowerPeak:
    """The day's peak, at the Paris wall-clock time it was reached (an offset is honoured)."""
    wall = _parse(datetime.fromisoformat, raw, path, "timestamp")
    at = wall.replace(tzinfo=PARIS) if wall.tzinfo is None else wall
    return PowerPeak(usage_point, at.astimezone(PARIS).date(), value, at.astimezone(UTC))


def _step(raw: object, path: str) -> timedelta:
    match = _STEP.fullmatch(raw) if isinstance(raw, str) else None
    if match is None:
        raise GatewayError(f"unexpected payload on {path}: bad step {raw!r}")
    amount, unit = int(match.group(1)), match.group(2)
    return timedelta(hours=amount) if unit == "H" else timedelta(minutes=amount)


def parse_consent(payload: Any, usage_point: str, path: str) -> Consent:
    """The usage point's standing on the account: listed and active, or refused."""
    if not isinstance(payload, list):
        raise GatewayError(f"unexpected payload on {path}: expected a list of usage points")
    entry = next(
        (
            item
            for item in payload
            if isinstance(item, dict) and str(item.get("usage_point_id")) == usage_point
        ),
        None,
    )
    if entry is None:
        valid, information = (
            False,
            (
                "the usage point is not on the gateway account: add it, with its Enedis consent, "
                "on www.v2.myelectricaldata.fr"
            ),
        )
    else:
        valid = _flag(entry.get("is_active"), path, "is_active")
        information = "" if valid else "the usage point is inactive on the gateway account"
    return Consent(usage_point, valid=valid, information=information)


def _situations(payload: Any, usage_point: str, path: str) -> list[dict[str, Any]]:
    """The contract situations of `usage_point`, withdrawal first, injection last.

    A self-consuming meter holds two: withdrawal (GRD-F, segment C*) and injection
    (GRD-A, segment P*). A situation carrying ANOTHER usage point's id is never
    taken; the gateway may also fill `usage_point_id` with a number that is no
    usage point id (10 digits), and such a situation is the one asked for.
    """
    if not isinstance(payload, list) or not payload:
        raise GatewayError(f"unexpected payload on {path}: no contract situation")
    if not all(isinstance(item, dict) for item in payload):
        raise GatewayError(f"unexpected payload on {path}: a situation is not an object")
    mine = [item for item in payload if not _of_another(item.get("usage_point_id"), usage_point)]
    if not mine:
        raise GatewayError(f"unexpected payload on {path}: usage point {usage_point} not in answer")
    return sorted(mine, key=_is_injection)


def _of_another(raw: object, usage_point: str) -> bool:
    """Whether `raw` names a usage point (14 digits) other than `usage_point`."""
    text = str(raw or "")
    return text != usage_point and len(text) == _PDL_DIGITS and text.isascii() and text.isdigit()


def _is_injection(situation: dict[str, Any]) -> bool:
    return "GRD-A" in str(situation.get("contract_type") or "") or str(
        situation.get("segment") or ""
    ).startswith("P")


def _holder(payload: Any, usage_point: str, path: str) -> dict[str, Any]:
    return _situations(payload, usage_point, path)[0]


def parse_contract(payload: Any, usage_point: str, path: str) -> Contract:
    if not isinstance(payload, dict):
        raise GatewayError(f"unexpected payload on {path}: expected an object")
    situation = _situations(payload.get("situation_contrat"), usage_point, path)[0]
    summary = payload.get("synthese_contrat")
    summary = summary if isinstance(summary, dict) else {}
    metering = payload.get("comptage")
    relay = metering.get("relais") if isinstance(metering, dict) else None
    relay = relay if isinstance(relay, dict) else {}
    return Contract(
        usage_point,
        segment=_optional_text(situation.get("segment")),
        subscribed_power=_power(situation.get("subscribed_power")),
        distribution_tariff=_optional_text(situation.get("distribution_tariff")),
        offpeak_hours=_optional_text(relay.get("plageHeuresCreuses")),
        last_activation_date=_optional_text(summary.get("consumption_last_activation_date")),
    )


def _power(raw: object) -> str | None:
    """`{"unit": "kVA", "value": "12"}` as the cache has always held it: `12 kVA`."""
    if isinstance(raw, dict):
        value, unit = raw.get("value"), raw.get("unit") or "kVA"
        return None if value is None else f"{value} {unit}"
    return _optional_text(raw)


def parse_address(payload: Any, usage_point: str, path: str) -> Address:
    address = payload.get("address") if isinstance(payload, dict) else None
    if not isinstance(address, dict):
        raise GatewayError(f"unexpected payload on {path}: no address object")
    postal_code, city = _postcode_and_city(_optional_text(address.get("postal_code_city")))
    return Address(
        usage_point,
        street=_optional_text(address.get("number_street_name")),
        locality=_optional_text(address.get("locality")),
        postal_code=postal_code,
        insee_code=_optional_text(address.get("insee_code")),
        city=city,
    )


def _postcode_and_city(raw: str | None) -> tuple[str | None, str | None]:
    """`75002 PARIS` as ("75002", "PARIS"); anything else is all city."""
    code, _, city = (raw or "").strip().partition(" ")
    if len(code) == 5 and code.isascii() and code.isdigit() and city.strip():
        return code, city.strip()
    return None, raw or None


def parse_tempo(payload: Any, path: str) -> list[TempoDay]:
    if not isinstance(payload, list):
        raise GatewayError(f"unexpected payload on {path}: expected a list of days")
    days = []
    for item in payload:
        if not isinstance(item, dict) or not isinstance(item.get("color"), str):
            raise GatewayError(f"unexpected payload on {path}: a day without a text color")
        day = _parse(date.fromisoformat, str(item.get("date")), path, "date")
        days.append(TempoDay(day, item["color"].upper()))
    return sorted(days, key=lambda day: day.day)


def _season_start(today: date) -> date:
    year = today.year if today.month >= _SEASON_START_MONTH else today.year - 1
    return date(year, _SEASON_START_MONTH, 1)


def count_tempo_season(days: list[TempoDay], first: date) -> TempoSeason:
    """The days of each color left: the season's allotment, less the days colored so far."""
    following = date(first.year + 1, first.month, first.day)
    blue = (following - first).days - sum(_TEMPO_DAYS.values())
    allotment = {TempoColor.BLUE: blue, **_TEMPO_DAYS}
    used = {color: sum(1 for day in days if day.color == color) for color in TempoColor}
    return TempoSeason({color: max(0, allotment[color] - used[color]) for color in TempoColor})


def parse_ecowatt(payload: Any, start: date, end: date, path: str) -> EcowattForecast:
    """Daily and hourly signals of the Paris days [start, end).

    `periode` is the Paris midnight of the signal's day, as a UTC time without an
    offset. `values[h]` is the level at h o'clock, Paris wall-clock time, for h in
    [hdebut, hfin] (the gateway fills the other hours with 0). On the March switch
    02:00 does not exist and is dropped; on the October one it is read as the
    first 02:00.
    """
    if not isinstance(payload, list):
        raise GatewayError(f"unexpected payload on {path}: expected a list of days")
    days: list[EcowattDay] = []
    hours: list[EcowattHour] = []
    for item in payload:
        if not isinstance(item, dict):
            raise GatewayError(f"unexpected payload on {path}: a day is not an object")
        midnight = _optional_datetime(item.get("periode"), path, "periode")
        values = item.get("values")
        if midnight is None or not isinstance(values, list):
            raise GatewayError(f"unexpected payload on {path}: bad Ecowatt signal")
        level = _whole_number(item.get("dvalue"), path)
        first = _whole_number(item.get("hdebut", 0), path)
        last = _whole_number(item.get("hfin", len(values) - 1), path)
        day = midnight.astimezone(PARIS).date()
        if not start <= day < end:
            continue
        days.append(EcowattDay(day, level, str(item.get("message") or "")))
        for hour in range(max(0, first), min(last, len(values) - 1) + 1):
            at = datetime.combine(day, time(hour), tzinfo=PARIS)
            if _exists(at):
                hours.append(EcowattHour(at.astimezone(UTC), _whole_number(values[hour], path)))
    hours.sort(key=lambda hour: hour.at)
    return EcowattForecast(tuple(sorted(days, key=lambda day: day.day)), tuple(hours))


def _exists(wall: datetime) -> bool:
    """Whether a Paris wall-clock time exists (02:00 on the March switch does not)."""
    return wall.astimezone(UTC).astimezone(PARIS).replace(tzinfo=None) == wall.replace(tzinfo=None)


def _provider_id(payload: Any, name: str, path: str) -> str:
    if not isinstance(payload, list):
        raise GatewayError(f"unexpected payload on {path}: expected a list of providers")
    for item in payload:
        if isinstance(item, dict) and item.get("name") == name and item.get("id"):
            return str(item["id"])
    raise GatewayError(f"{path}: the gateway lists no provider {name}")


def _start_in_force(offer: dict[str, Any], path: str, now: datetime) -> datetime | None:
    """When an offer in force at `now` started; None if inactive, coming or ended."""
    active = offer.get("is_active")
    if active is not None and not _flag(active, path, "is_active"):  # absent: active
        return None
    start = _optional_datetime(offer.get("valid_from"), path, "valid_from") or _EPOCH
    end = _optional_datetime(offer.get("valid_to"), path, "valid_to")
    if start > now or (end is not None and end <= now):
        return None
    return start


def parse_tempo_prices(payload: Any, path: str, now: datetime) -> list[TempoPrice]:
    """The six prices of EDF's Tempo offer in force at `now`.

    EDF's only Tempo offer is the regulated one, named "Tempo" ("Tarif Bleu" names
    its Base and HC/HP options). The gateway keeps ended and coming grids too: the
    one in force is active, started, not ended, and the newest of those. Tempo's
    prices per kWh are the same whatever the subscribed power: any power's offer
    gives them.
    """
    if not isinstance(payload, list):
        raise GatewayError(f"unexpected payload on {path}: expected a list of offers")
    in_force = [
        (start, item)
        for item in payload
        if isinstance(item, dict)
        and item.get("offer_type") == "TEMPO"
        and (start := _start_in_force(item, path, now)) is not None
    ]
    if not in_force:
        raise GatewayError(f"{path}: the gateway lists no Tempo offer of {_EDF} in force")
    offer = max(in_force, key=lambda pair: pair[0])[1]
    prices = []
    for (color_name, period_name), (color, period) in _TEMPO_PRICE_KEYS.items():
        raw = offer.get(f"tempo_{color_name}_{period_name}")
        try:
            amount = Decimal(str(raw))
        except InvalidOperation as exc:
            raise GatewayError(f"unexpected payload on {path}: bad price {raw!r}") from exc
        if not amount.is_finite():
            raise GatewayError(f"unexpected payload on {path}: bad price {raw!r}")
        prices.append(TempoPrice(color, period, amount))
    return prices


def _whole_number(raw: object, path: str) -> int:
    """Enedis sends integers, usually as text ("5250"); anything else is refused."""
    if isinstance(raw, bool) or not isinstance(raw, str | int | float):
        raise GatewayError(f"unexpected payload on {path}: bad value {raw!r}")
    try:
        number = float(raw)
    except ValueError as exc:
        raise GatewayError(f"unexpected payload on {path}: bad value {raw!r}") from exc
    if not number.is_integer():
        raise GatewayError(f"unexpected payload on {path}: value {raw!r} is not a whole number")
    return int(number)


def _optional_text(raw: object) -> str | None:
    return None if raw is None else str(raw)


def _optional_datetime(raw: object, path: str, what: str) -> datetime | None:
    if raw is None or raw == "":
        return None
    if not isinstance(raw, str):
        raise GatewayError(f"unexpected payload on {path}: bad {what} {raw!r}")
    text = raw.replace(" ", "T")
    try:
        parsed = datetime.fromisoformat(text)
    except ValueError as exc:
        raise GatewayError(f"unexpected payload on {path}: bad {what} {raw!r}") from exc
    if parsed.tzinfo is None:
        # Gateway timestamps without an offset are UTC civil times.
        return parsed.replace(tzinfo=UTC)
    return parsed.astimezone(UTC)


def _flag(raw: object, path: str, what: str) -> bool:
    """A boolean the gateway may send as JSON, 0/1 or text; absent is False, "false" never True."""
    if raw is None:
        return False
    if isinstance(raw, bool):
        return raw
    if isinstance(raw, int) and raw in (0, 1):
        return bool(raw)
    if isinstance(raw, str) and raw.strip().lower() in ("true", "false", "1", "0"):
        return raw.strip().lower() in ("true", "1")
    raise GatewayError(f"unexpected payload on {path}: bad {what} {raw!r}")


def _parse[T](parser: Callable[[str], T], raw: str, path: str, what: str) -> T:
    try:
        return parser(raw)
    except ValueError as exc:
        raise GatewayError(f"unexpected payload on {path}: bad {what} {raw!r}") from exc

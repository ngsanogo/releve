"""One sync pass: Tempo and Ecowatt, then every usage point, then every exporter.

The rules a pass lives by:

* one pass at a time per database, across processes (an advisory file lock);
* a quota refusal, a refused token or an unreachable gateway stops the usage
  point it concerns — never the others;
* consent is checked before metering; a usage point the gateway does not let
  releve read stops there, without burning the rest of the budget;
* a customer resource the gateway cannot give is asked again a day later, not
  on every pass;
* a load-curve day published only partially is asked again until it is settled,
  but only inside a call made for a missing day, and past the gateway's cache;
* recent days the gateway holds nothing for yet are not a failure: Enedis has
  not published them, and the next pass asks again; older ones are, as the
  gateway owes them;
* a day the gateway holds nothing for becomes a confirmed gap only once it is
  settled and the gateway has delivered this meter's data for that day or a later
  one: a failing gateway's silence proves nothing;
* every answer is cached before any exporter runs; exporters read the cache
  from where they last stopped, so a failed delivery is retried, not lost;
* every outcome, success or failure, is journaled.
"""

from __future__ import annotations

import fcntl
import logging
from collections import deque
from collections.abc import Iterator, Sequence
from contextlib import contextmanager
from dataclasses import dataclass, replace
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import assert_never

from releve.clock import Clock, paris_today, utc_now
from releve.config import Settings, UsagePointSettings
from releve.curve import incomplete_days
from releve.domain import CustomerResource, Dataset, Direction
from releve.errors import (
    AuthError,
    ExportError,
    GatewayError,
    GatewayUnreachableError,
    NotFoundError,
    PeriodRefusedError,
    RetryLaterError,
    SyncAlreadyRunningError,
    WindowRejectedError,
)
from releve.exporters import Exporter
from releve.gateway import Gateway
from releve.planning import (
    ONE_DAY,
    PUBLISHED_WITHIN_DAYS,
    SETTLE_DAYS,
    history_start,
    missing_days,
    plan_windows,
    settled_gaps,
)
from releve.quota import RTE_BUCKET
from releve.store import Store

log = logging.getLogger(__name__)

JOURNAL_KEEP = timedelta(days=90)
GATEWAY_CALLS_KEEP = timedelta(days=30)
TEMPO_BACKFILL = timedelta(days=30)
# A customer resource the gateway could not give is asked again after this long.
CUSTOMER_RETRY = timedelta(days=1)

_DIRECTION = {
    Dataset.DAILY_CONSUMPTION: Direction.CONSUMPTION,
    Dataset.DAILY_PRODUCTION: Direction.PRODUCTION,
    Dataset.CURVE_CONSUMPTION: Direction.CONSUMPTION,
    Dataset.CURVE_PRODUCTION: Direction.PRODUCTION,
}


@dataclass(frozen=True, slots=True)
class Outcome:
    """What a pass did for one subject: a usage point, `rte`, or `export:<name>`."""

    subject: str
    ok: bool
    detail: str
    retry_at: datetime | None = None  # a refusal stopped it until then


# Failures that are not one window's doing: no further call can succeed this pass.
_STOPS_THE_USAGE_POINT = (RetryLaterError, AuthError, GatewayUnreachableError)


@dataclass(frozen=True, slots=True)
class Fetched:
    """What fetching one dataset did: cached rows changed, whether recent days are awaited,
    and the first failure met, if any."""

    changed: int
    awaiting_publication: bool
    problem: GatewayError | None = None

    def __str__(self) -> str:
        return f"+{self.changed}" + (" (not published yet)" if self.awaiting_publication else "")


@dataclass(frozen=True, slots=True)
class PassReport:
    run_id: int
    outcomes: tuple[Outcome, ...]

    @property
    def ok(self) -> bool:
        return all(outcome.ok for outcome in self.outcomes)

    @property
    def resume_at(self) -> datetime | None:
        """When the earliest refusal this pass met lifts: a pass then may do what it could not."""
        return min((o.retry_at for o in self.outcomes if o.retry_at is not None), default=None)


def run_pass(
    settings: Settings,
    gateway: Gateway,
    store: Store,
    exporters: Sequence[Exporter],
    clock: Clock = utc_now,
) -> PassReport:
    """Run one complete pass; raises `SyncAlreadyRunningError` if another one is running."""
    with exclusive_pass(store.path):
        started = clock()
        today = paris_today(started)
        run_id = store.start_run(started)
        outcomes: list[Outcome] = []

        def journal(outcome: Outcome) -> None:
            store.record_event(run_id, clock(), outcome.subject, outcome.ok, outcome.detail)
            level = logging.INFO if outcome.ok else logging.WARNING
            log.log(level, "%s: %s", outcome.subject, outcome.detail)
            outcomes.append(outcome)

        if settings.sync.rte_signals:
            journal(sync_rte(gateway, store, today, clock))
        for usage_point in settings.usage_points:
            journal(sync_usage_point(usage_point, settings, gateway, store, run_id, today, clock))
        for exporter in exporters:
            journal(export(exporter, store, run_id, clock))

        finished = clock()
        store.prune_journal(
            runs_before=finished - JOURNAL_KEEP, calls_before=finished - GATEWAY_CALLS_KEEP
        )
        store.finish_run(run_id, finished)
    return PassReport(run_id, tuple(outcomes))


@contextmanager
def exclusive_pass(database: Path) -> Iterator[None]:
    """Hold the database's pass lock, or raise at once if another process holds it."""
    lock_path = database.with_name(f"{database.name}.lock")
    with lock_path.open("a") as handle:
        try:
            fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as exc:
            raise SyncAlreadyRunningError(f"another sync pass is running ({lock_path})") from exc
        try:
            yield
        finally:
            fcntl.flock(handle, fcntl.LOCK_UN)


def sync_rte(gateway: Gateway, store: Store, today: date, clock: Clock = utc_now) -> Outcome:
    """Tempo colors, Ecowatt (daily + hourly); Tempo season and prices once per Paris day."""
    try:
        tempo = gateway.tempo(today - TEMPO_BACKFILL, today + timedelta(days=2))
        store.upsert_tempo(tempo)
        # RTE publishes Ecowatt up to three days ahead; yesterday's signal comes along.
        forecast = gateway.ecowatt(today - timedelta(days=1), today + timedelta(days=4))
        store.upsert_ecowatt(forecast.days)
        store.upsert_ecowatt_hours(forecast.hours)
        detail = (
            f"tempo: {len(tempo)} days, ecowatt: {len(forecast.days)} days/"
            f"{len(forecast.hours)} hours"
        )
        fetched_at = store.tempo_extras_fetched_at()
        if fetched_at is None or paris_today(fetched_at) < today:
            now = clock()
            store.upsert_tempo_season(gateway.tempo_season(), at=now)
            prices = gateway.tempo_prices()
            store.upsert_tempo_prices(prices, at=now)
            detail += f", season + {len(prices)} prices"
    except GatewayError as exc:
        return Outcome(RTE_BUCKET, False, _said(exc, RTE_BUCKET), _lifts_at(exc))
    return Outcome(RTE_BUCKET, True, detail)


def sync_usage_point(
    usage_point: UsagePointSettings,
    settings: Settings,
    gateway: Gateway,
    store: Store,
    run_id: int,
    today: date,
    clock: Clock = utc_now,
) -> Outcome:
    now = clock()
    history_days = settings.sync.history_days
    # Gaps recorded during a gateway outage, before this rule: no later data vouches for them.
    store.forget_gaps_after(usage_point.id, newest_metering_day(store, usage_point.id))
    customer_due = due_customer_resources(usage_point, settings, store, now)
    todo = {
        dataset: backlog(store, usage_point.id, dataset, history_days, today)
        for dataset in usage_point.datasets
    }
    if not customer_due and not any(todo.values()):
        return Outcome(usage_point.id, True, "nothing to fetch")  # an idle pass asks nothing

    try:
        consent = gateway.consent(usage_point.id)
        store.upsert_consent(consent, at=now)
    except GatewayError as exc:
        return Outcome(usage_point.id, False, _said(exc, usage_point.id), _lifts_at(exc))
    if not consent.valid:
        reason = consent.information or "the gateway gives no reason"
        return Outcome(usage_point.id, False, f"consent refused: {reason}")
    changes = ["consent ok"]
    problems: list[str] = []

    try:
        refreshed, problems = sync_customer(usage_point, customer_due, gateway, store, now)
        changes.extend(refreshed)
    except (RetryLaterError, AuthError, GatewayUnreachableError) as exc:
        problems.append(_said(exc, usage_point.id))
        detail = "; ".join(filter(None, [", ".join(changes), *problems]))
        return Outcome(usage_point.id, False, detail, _lifts_at(exc))

    if CustomerResource.CONTRACT in refreshed:  # its activation date may move the window
        todo = {
            dataset: backlog(store, usage_point.id, dataset, history_days, today)
            for dataset in usage_point.datasets
        }
    retry_at: datetime | None = None
    for dataset, missing in todo.items():
        fetched = sync_dataset(
            usage_point.id, dataset, missing, history_days, gateway, store, run_id, today
        )
        if fetched.changed or fetched.problem is None:
            changes.append(f"{dataset} {fetched}")
        if fetched.problem is not None:
            problems.append(_said(fetched.problem, usage_point.id))
            if isinstance(fetched.problem, _STOPS_THE_USAGE_POINT):
                retry_at = _lifts_at(fetched.problem)
                break  # nothing more can be asked for this usage point right now
    detail = "; ".join(filter(None, [", ".join(changes), *problems])) or "nothing to fetch"
    return Outcome(usage_point.id, not problems, detail, retry_at)


def _lifts_at(error: GatewayError) -> datetime | None:
    """When a call may go out again after `error`, for a refusal that ends."""
    return error.retry_at if isinstance(error, RetryLaterError) else None


def _said(error: GatewayError, subject: str) -> str:
    """What `error` says, for an outcome filed under `subject`: the governor's refusal
    leads with its bucket, and that is the subject, named already."""
    return str(error).removeprefix(f"{subject}: ")


def due_customer_resources(
    usage_point: UsagePointSettings, settings: Settings, store: Store, now: datetime
) -> list[CustomerResource]:
    """The enabled customer resources to fetch now.

    A resource is due when its cached copy is missing or older than the refresh
    period — unless its last fetch failed less than `CUSTOMER_RETRY` ago.
    """
    refresh_after = timedelta(days=settings.sync.customer_refresh_days)
    failures = store.customer_failures(usage_point.id)
    return [
        resource
        for resource in usage_point.customer_resources
        if _due(store.customer_fetched_at(usage_point.id, resource), now, refresh_after)
        and (resource not in failures or _due(failures[resource].failed_at, now, CUSTOMER_RETRY))
    ]


def sync_customer(
    usage_point: UsagePointSettings,
    due: Sequence[CustomerResource],
    gateway: Gateway,
    store: Store,
    now: datetime,
) -> tuple[list[str], list[str]]:
    """Refresh the `due` customer resources; returns those refreshed and the problems met.

    A resource the gateway cannot give is recorded as failed, which holds its
    next attempt back, and does not keep the others from refreshing. A quota,
    token or transport failure is not the resource's doing: it is raised, as
    nothing more can be asked for this usage point. A configured `offpeak_hours`
    overrides whatever the gateway (or its empty answer) held for the contract.
    """
    pdl = usage_point.id
    changed: list[str] = []
    problems: list[str] = []
    for resource in due:
        try:
            match resource:
                case CustomerResource.CONTRACT:
                    contract = gateway.contract(pdl)
                    if usage_point.offpeak_hours:
                        contract = replace(contract, offpeak_hours=usage_point.offpeak_hours)
                    store.upsert_contract(contract, at=now)
                case CustomerResource.IDENTITY:
                    store.upsert_identity(gateway.identity(pdl), at=now)
                case CustomerResource.CONTACT:
                    store.upsert_contact(gateway.contact(pdl), at=now)
                case CustomerResource.ADDRESSES:
                    store.upsert_address(gateway.addresses(pdl), at=now)
                case _:
                    assert_never(resource)
        except RetryLaterError, AuthError, GatewayUnreachableError:
            raise
        except GatewayError as exc:
            store.record_customer_failure(pdl, resource, at=now, detail=str(exc))
            problems.append(str(exc))
            continue
        changed.append(resource)
    return changed, problems


def _due(fetched_at: datetime | None, now: datetime, refresh_after: timedelta) -> bool:
    return fetched_at is None or now - fetched_at >= refresh_after


def backlog(
    store: Store, usage_point: str, dataset: Dataset, history_days: int, today: date
) -> list[date]:
    """The days of the history window still to fetch, newest first.

    A day is still to fetch while it holds no data and is not a confirmed gap. The
    window starts no earlier than the contract's last activation, when it is cached.
    """
    start = _history_window_start(store, usage_point, dataset, history_days, today)
    known = store.days_with_data(usage_point, dataset, start, today)
    known |= store.confirmed_gaps(usage_point, dataset, start, today)
    return missing_days(start, today, known)


def confirmed_gap_days(
    store: Store, usage_point: str, dataset: Dataset, history_days: int, today: date
) -> set[date]:
    """Confirmed gaps inside the history window — settled days Enedis has nothing for."""
    start = _history_window_start(store, usage_point, dataset, history_days, today)
    return store.confirmed_gaps(usage_point, dataset, start, today)


def _history_window_start(
    store: Store, usage_point: str, dataset: Dataset, history_days: int, today: date
) -> date:
    return history_start(today, dataset, history_days, _activated_on(store, usage_point))


def _activated_on(store: Store, usage_point: str) -> date | None:
    contract = store.contract(usage_point)
    return contract.activated_on if contract is not None else None


def partial_days(
    store: Store, usage_point: str, dataset: Dataset, history_days: int, today: date
) -> set[date]:
    """The unsettled days of a load-curve dataset whose curve is not a complete grid yet.

    Enedis may publish a curve day partially and complete it later. Such a day is
    worth asking for again, but not worth a call: it rides along in the windows
    of the missing days — and each new day brings one, yesterday. Once settled,
    an incomplete day is kept as it is.
    """
    if not dataset.is_curve:
        return set()
    unsettled = today - timedelta(days=SETTLE_DAYS - 1)
    activated_on = _activated_on(store, usage_point)
    start = max(history_start(today, dataset, history_days, activated_on), unsettled)
    return incomplete_days(store.curve(usage_point, _DIRECTION[dataset], start, today))


def sync_dataset(
    usage_point: str,
    dataset: Dataset,
    missing: Sequence[date],
    history_days: int,
    gateway: Gateway,
    store: Store,
    run_id: int,
    today: date,
) -> Fetched:
    """Fetch the `missing` days of `dataset` (see `backlog`).

    Partial load-curve days ride along (see `partial_days`). A window holding a
    partial day, or an unsettled missing day, skips the gateway's cache: its copy
    may be a partial answer, and observed live it can also keep serving a cached
    HTTP 429 forever.

    A window the gateway holds nothing for (404) or refuses (400) is skipped. When
    all the missing days it holds are settled (typically beyond what Enedis keeps),
    and the gateway has delivered a later day, they become confirmed gaps. Otherwise
    a 404 on recent days means Enedis has not published them yet (observed live:
    every night, until the morning) and the next pass asks again; days older than
    `PUBLISHED_WITHIN_DAYS` and later than the meter's newest data, whether answered
    404 or left out of a success, are owed by the gateway: the dataset's problem.
    A 400 on unsettled days is too. So is any other failure of one window
    (an HTTP 500, an unreadable answer): the other windows are still asked, and that
    one again next pass. A quota, token or transport failure ends the dataset at
    once — nothing more can be asked — keeping what the earlier windows brought.

    Enedis refuses a whole window that starts before its history does: before the
    load curve was collected, a day no contract tells. A refused window of settled
    days that ends next to a day the cache holds may be that one, refused for its
    oldest days only: it is asked again in this pass as two halves, the newer first,
    and so on down to the day the history starts — a handful of calls, even for a
    year of daily data. A half or an older window that ends next to a gap is not
    split: the one call that refuses it settles its days.

    A period Enedis refuses (`PeriodRefusedError`) while the cache holds a later day
    of the dataset is refused for good, however recent: searched and settled the same
    way. The newest window has no later day yet: its newest day is asked alone, and
    the rest follows only if that day came — else the refusal is reported, at the
    cost of that one call (so answers a load curve Enedis never collected, or one
    whose first day is not published yet).
    """
    partial = partial_days(store, usage_point, dataset, history_days, today) if missing else set()
    unsettled_from = today - timedelta(days=SETTLE_DAYS - 1)
    owed_before = today - timedelta(days=PUBLISHED_WITHIN_DAYS)
    newest = newest_metering_day(store, usage_point)
    latest = store.latest_day(usage_point, dataset)
    # A refused window whose newest day is asked alone: its refusal and its other days.
    probed: dict[date, tuple[WindowRejectedError, tuple[date, date]]] = {}
    owed: list[date] = []
    changed = 0
    awaiting_publication = False
    problem: GatewayError | None = None
    windows = deque(plan_windows(missing, dataset.window_days, refresh=partial))
    while windows:
        start, end = windows.popleft()
        asked = [day for day in missing if start <= day < end]
        use_cache = not (
            any(start <= day < end for day in partial)
            or any(day >= unsettled_from for day in asked)
        )
        settled = max(asked) <= today - timedelta(days=SETTLE_DAYS)
        try:
            delivered, window_changes = _fetch_window(
                dataset, usage_point, start, end, gateway, store, run_id, use_cache=use_cache
            )
        except NotFoundError:
            # A day no later data of this meter vouches for, and Enedis has long published:
            # the gateway owes it. Any other may still come, or is a day Enedis has nothing for.
            lagging = [day for day in asked if (newest is None or day > newest)]
            window_owed = [day for day in lagging if day < owed_before]
            owed.extend(window_owed)
            if not settled:
                awaiting_publication |= len(window_owed) < len(asked)
                continue
            store.add_confirmed_gaps(usage_point, dataset, settled_gaps(asked, (), today, newest))
            continue
        except WindowRejectedError as exc:
            period = isinstance(exc, PeriodRefusedError)
            for_good = settled or (period and latest is not None and max(asked) < latest)
            if (
                for_good
                and len(asked) > 1
                and _holds(store, usage_point, dataset, asked[0] + ONE_DAY)
            ):
                newer, older = asked[: len(asked) // 2], asked[len(asked) // 2 :]
                windows.extendleft((min(half), max(half) + ONE_DAY) for half in (older, newer))
                continue
            if not for_good:
                if period and len(asked) > 1:
                    probed[asked[0]] = (exc, (start, asked[0]))
                    windows.appendleft((asked[0], asked[0] + ONE_DAY))
                else:
                    problem = problem or exc
                continue
            if not settled:
                store.add_confirmed_gaps(usage_point, dataset, asked)
                continue
            delivered, window_changes = set(), 0
        except _STOPS_THE_USAGE_POINT as exc:
            return Fetched(changed, awaiting_publication, exc)
        except GatewayError as exc:
            problem = problem or exc
            continue
        changed += window_changes
        newest = max(delivered | ({newest} if newest else set()), default=None)
        latest = max(delivered | ({latest} if latest else set()), default=None)
        if start in delivered and start in probed:
            windows.appendleft(probed.pop(start)[1])
        gaps = settled_gaps(asked, delivered, today, newest)
        store.add_confirmed_gaps(usage_point, dataset, gaps)
        # An empty success owes those days as much as a 404 (daily data is answered so).
        owed.extend(
            day
            for day in asked
            if day not in delivered and day < owed_before and (newest is None or day > newest)
        )
    for refusal, _ in probed.values():  # its newest day did not come: nothing was learnt
        problem = problem or refusal
    if owed:
        problem = problem or NotFoundError(
            f"{dataset}: the gateway holds nothing for {min(owed)} → {max(owed)} "
            f"({len(owed)} days it should hold by now)"
        )
    return Fetched(changed, awaiting_publication, problem)


def _holds(store: Store, usage_point: str, dataset: Dataset, day: date) -> bool:
    return bool(store.days_with_data(usage_point, dataset, day, day + ONE_DAY))


def newest_metering_day(store: Store, usage_point: str) -> date | None:
    """The newest day the usage point holds any metering data for: until then, the
    gateway was serving this meter's data."""
    return max(filter(None, (store.latest_day(usage_point, d) for d in Dataset)), default=None)


def _fetch_window(
    dataset: Dataset,
    usage_point: str,
    start: date,
    end: date,
    gateway: Gateway,
    store: Store,
    run_id: int,
    *,
    use_cache: bool,
) -> tuple[set[date], int]:
    """Fetch [start, end), cache what falls inside it; return the days delivered and rows changed.

    Answers are clamped to the window because the gateway sometimes returns more
    than asked (observed live: the load curve includes the `end` day).
    `use_cache` only matters to the load curve, the one dataset with partial days.
    """
    match dataset:
        case Dataset.DAILY_CONSUMPTION | Dataset.DAILY_PRODUCTION:
            answer = gateway.daily(usage_point, _DIRECTION[dataset], start, end)
            daily = [reading for reading in answer if start <= reading.day < end]
            return {reading.day for reading in daily}, store.upsert_daily(run_id, daily)
        case Dataset.CURVE_CONSUMPTION | Dataset.CURVE_PRODUCTION:
            answer_curve = gateway.load_curve(
                usage_point, _DIRECTION[dataset], start, end, use_cache=use_cache
            )
            points = [point for point in answer_curve if start <= point.day < end]
            return {point.day for point in points}, store.upsert_curve(run_id, points)
        case Dataset.MAX_POWER:
            answer_peaks = gateway.max_power(usage_point, start, end)
            peaks = [peak for peak in answer_peaks if start <= peak.day < end]
            return {peak.day for peak in peaks}, store.upsert_peaks(run_id, peaks)
        case _:
            assert_never(dataset)


def export(exporter: Exporter, store: Store, run_id: int, clock: Clock = utc_now) -> Outcome:
    """Deliver what changed since the exporter's cursor; advance the cursor only on success."""
    subject = f"export:{exporter.name}"
    after_run = store.export_cursor(exporter.sink)
    try:
        detail = exporter.export(store, after_run=after_run, up_to_run=run_id)
    except ExportError as exc:
        return Outcome(subject, False, str(exc))
    if not store.advance_export_cursor(exporter.sink, run_id, clock(), expected=after_run):
        detail += "; its cursor was reset meanwhile, the next pass delivers from there"
    return Outcome(subject, True, detail)

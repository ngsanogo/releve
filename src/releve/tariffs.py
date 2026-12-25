"""Tariff periods: off-peak hours from the contract, energy per period.

* Off-peak hours come from the contract, as Enedis publishes them, e.g.
  "HC (22H00-6H00)" or "HC (1H30-7H30;12H30-14H30)", or from the gateway
  account's schedule (plain "22h30-06h30", a list of ranges, or seasonal winter/summer).
  A metering interval belongs to the period its START falls in, in Paris
  wall-clock time.
* Energy is split only for days whose load curve is a complete grid
  (`curve.intervals`) — a split built on missing intervals would be wrong.
"""

from __future__ import annotations

import json
import re
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import date, datetime, time
from typing import Any

from releve.clock import PARIS
from releve.curve import intervals
from releve.domain import LoadCurvePoint, Period

# Enedis "22H00-6H00", the gateway "22h30-06h30" / "22:00-06:00", optional minutes.
# The blanks before the dash belong to the minutes' group: two `\s*` on either
# side of an optional group would share a run of blanks in every possible way.
_RANGE = re.compile(r"(\d{1,2})\s*[hH:]\s*(?:(\d{2})\s*)?-\s*(\d{1,2})\s*[hH:]\s*(\d{2})?")
_HC_WRAPPER = re.compile(r"HC\s*\(([^)]*)\)", re.IGNORECASE)
# TURPE 7 seasonal off-peak: summer 1 April-31 October, winter the rest.
_SUMMER_MONTHS = frozenset(range(4, 11))
_SEASONS = "seasons"


@dataclass(frozen=True, slots=True)
class OffpeakHours:
    """Off-peak ranges [start, end) in Paris wall-clock time; a range may cross midnight.

    When `since` is set, days on or after it use `summer` or `winter` when that
    season has ranges; otherwise the usual `ranges` apply (and before `since`).
    """

    ranges: tuple[tuple[time, time], ...]
    summer: tuple[tuple[time, time], ...] = ()
    winter: tuple[tuple[time, time], ...] = ()
    since: date | None = None

    @classmethod
    def parse(cls, text: str | None) -> OffpeakHours | None:
        """Read Enedis' notation or the gateway's JSON schedule; None when nothing usable."""
        if text is None or not (stripped := text.strip()):
            return None
        if stripped.startswith("{"):
            try:
                return cls.from_account(json.loads(stripped))
            except json.JSONDecodeError, TypeError, ValueError:
                return None
        return cls.from_account(stripped)

    @classmethod
    def from_account(cls, raw: Any) -> OffpeakHours | None:
        """The gateway account's schedule: a string, a list of ranges, or `{ranges, seasons}`."""
        if raw is None or raw == "":
            return None
        if isinstance(raw, str):
            ranges = _ranges_from_text(raw)
            return cls(tuple(ranges)) if ranges else None
        if isinstance(raw, list):
            ranges = _ranges_from_values(raw)
            return cls(tuple(ranges)) if ranges else None
        if not isinstance(raw, dict):
            return None
        ranges = _ranges_from_values(raw.get("ranges"))
        if not ranges:
            # {"default": "HC (…)"} or day-keyed maps — skip the seasons key.
            ranges = _ranges_from_values([value for key, value in raw.items() if key != _SEASONS])
        summer: tuple[tuple[time, time], ...] = ()
        winter: tuple[tuple[time, time], ...] = ()
        since: date | None = None
        seasons = raw.get(_SEASONS)
        if isinstance(seasons, dict):
            summer = tuple(_ranges_from_values(seasons.get("summer")))
            winter = tuple(_ranges_from_values(seasons.get("winter")))
            if seasons.get("since"):
                try:
                    since = date.fromisoformat(str(seasons["since"])[:10])
                except ValueError:
                    since = None
        if not ranges and not summer and not winter:
            return None
        return cls(tuple(ranges), summer=summer, winter=winter, since=since)

    def for_day(self, day: date) -> tuple[tuple[time, time], ...]:
        """The ranges that apply on `day` (seasonal when in force)."""
        if self.since is not None and day >= self.since:
            seasonal = self.summer if day.month in _SUMMER_MONTHS else self.winter
            if seasonal:
                return seasonal
        return self.ranges

    def contains(self, moment: time, *, day: date | None = None) -> bool:
        ranges = self.for_day(day) if day is not None else self.ranges
        for start, end in ranges:
            if start < end and start <= moment < end:
                return True
            if start > end and (moment >= start or moment < end):
                return True
        return False

    def as_stored(self) -> str:
        """Canonical form kept on the contract: Enedis text, or JSON when seasonal."""
        if self.summer or self.winter or self.since is not None:
            payload: dict[str, Any] = {}
            if self.ranges:
                payload["ranges"] = [_format_range(start, end) for start, end in self.ranges]
            seasons: dict[str, Any] = {}
            if self.since is not None:
                seasons["since"] = self.since.isoformat()
            if self.summer:
                seasons["summer"] = [_format_range(start, end) for start, end in self.summer]
            if self.winter:
                seasons["winter"] = [_format_range(start, end) for start, end in self.winter]
            if seasons:
                payload[_SEASONS] = seasons
            return json.dumps(payload, separators=(",", ":"))
        return "HC (" + ";".join(_format_enedis(start, end) for start, end in self.ranges) + ")"

    def __str__(self) -> str:
        if self.summer or self.winter:
            bits = []
            if self.ranges:
                bits.append(f"usual {self._join(self.ranges)}")
            if self.winter:
                bits.append(f"winter {self._join(self.winter)}")
            if self.summer:
                bits.append(f"summer {self._join(self.summer)}")
            if self.since is not None:
                bits.append(f"since {self.since}")
            return "; ".join(bits)
        return self._join(self.ranges)

    @staticmethod
    def _join(ranges: tuple[tuple[time, time], ...]) -> str:
        return ", ".join(f"{start:%H:%M}-{end:%H:%M}" for start, end in ranges)


def period_at(moment: datetime, offpeak: OffpeakHours) -> Period:
    local = moment.astimezone(PARIS)
    clock = local.time().replace(tzinfo=None)
    return Period.OFFPEAK if offpeak.contains(clock, day=local.date()) else Period.PEAK


def daily_energy_by_period(
    day: date, points: Sequence[LoadCurvePoint], offpeak: OffpeakHours
) -> dict[Period, float] | None:
    """Wh per period over the whole day, or None when the curve is not a complete grid."""
    day_intervals = intervals(day, points)
    if day_intervals is None:
        return None
    totals = dict.fromkeys(Period, 0.0)
    for interval in day_intervals:
        totals[period_at(interval.start, offpeak)] += interval.wh
    return totals


def _ranges_from_values(raw: Any) -> list[tuple[time, time]]:
    if raw is None or raw == "":
        return []
    if isinstance(raw, str):
        return _ranges_from_text(raw)
    if isinstance(raw, dict) and "start" in raw and "end" in raw:
        return _ranges_from_text(f"{raw['start']}-{raw['end']}")
    if isinstance(raw, list):
        found: list[tuple[time, time]] = []
        for item in raw:
            for pair in _ranges_from_values(item):
                if pair not in found:
                    found.append(pair)
        return found
    return []


def _ranges_from_text(text: str) -> list[tuple[time, time]]:
    wrapped = _HC_WRAPPER.search(text)
    content = wrapped.group(1) if wrapped else text
    ranges: list[tuple[time, time]] = []
    for start_h, start_m, end_h, end_m in _RANGE.findall(content):
        try:
            start = time(int(start_h) % 24, int(start_m or 0))
            end_hour, end_minute = int(end_h), int(end_m or 0)
            if end_hour == 24 and end_minute == 0:
                end = time(0, 0)
            else:
                end = time(end_hour % 24, end_minute)
        except ValueError:
            return []
        if start == end:
            return []
        ranges.append((start, end))
    return ranges


def _format_range(start: time, end: time) -> str:
    return f"{start:%H:%M}-{end:%H:%M}"


def _format_enedis(start: time, end: time) -> str:
    return f"{start.hour}H{start.minute:02d}-{end.hour}H{end.minute:02d}"

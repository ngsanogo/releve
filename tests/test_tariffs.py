"""Off-peak hours parsing and energy splits."""

from __future__ import annotations

from datetime import date, datetime, time, timedelta

from releve.clock import PARIS, day_start
from releve.domain import Direction, LoadCurvePoint, Period
from releve.tariffs import OffpeakHours, daily_energy_by_period, period_at


def test_offpeak_hours_parse_overnight_and_split_ranges() -> None:
    overnight = OffpeakHours.parse("HC (22H00-6H00)")
    assert overnight is not None
    assert overnight.contains(
        datetime(2026, 9, 12, 23, 0, tzinfo=PARIS).time().replace(tzinfo=None)
    )
    assert overnight.contains(
        datetime(2026, 9, 12, 5, 59, tzinfo=PARIS).time().replace(tzinfo=None)
    )
    assert not overnight.contains(
        datetime(2026, 9, 12, 12, 0, tzinfo=PARIS).time().replace(tzinfo=None)
    )

    split = OffpeakHours.parse("HC (1H30-7H30;12H30-14H30)")
    assert split is not None
    assert len(split.ranges) == 2


def test_v2_and_colon_schedules_parse() -> None:
    assert OffpeakHours.parse("22h30-06h30") is not None
    assert OffpeakHours.parse('{"default":"22:00-06:00"}') is not None
    assert OffpeakHours.from_v2(["02:00-07:00", "12:00-14:00"]) is not None


def test_seasonal_offpeak_follows_the_paris_day() -> None:
    """TURPE 7: summer 1 April-31 October, winter the rest, after `since`."""
    schedule = OffpeakHours.from_v2(
        {
            "ranges": ["22:00-06:00"],
            "seasons": {
                "since": "2025-11-01",
                "winter": ["22:00-06:00"],
                "summer": ["02:00-06:00", "11:00-15:00"],
            },
        }
    )
    assert schedule is not None
    assert schedule.for_day(date(2025, 10, 31)) == ((time(22, 0), time(6, 0)),)  # before since
    assert schedule.for_day(date(2026, 1, 15)) == ((time(22, 0), time(6, 0)),)  # winter
    assert schedule.for_day(date(2026, 7, 1)) == (
        (time(2, 0), time(6, 0)),
        (time(11, 0), time(15, 0)),
    )
    noon = time(12, 0)
    assert schedule.contains(noon, day=date(2026, 7, 1))
    assert not schedule.contains(noon, day=date(2026, 1, 15))
    assert "winter" in str(schedule)
    assert OffpeakHours.parse(schedule.as_stored()) == schedule


def test_daily_energy_by_period_needs_a_complete_curve() -> None:
    day = date(2026, 9, 10)
    offpeak = OffpeakHours.parse("HC (22H00-6H00)")
    assert offpeak is not None
    step = timedelta(minutes=30)
    start = day_start(day)
    points = [
        LoadCurvePoint("01234567890123", Direction.CONSUMPTION, start + step * k, 1000)
        for k in range(1, 49)
    ]
    # 1000 W for 8 off-peak hours and 16 peak hours.
    assert daily_energy_by_period(day, points, offpeak) == {
        Period.PEAK: 16000.0,
        Period.OFFPEAK: 8000.0,
    }
    assert period_at(start + timedelta(hours=23), offpeak) is Period.OFFPEAK
    assert daily_energy_by_period(day, points[:-1], offpeak) is None

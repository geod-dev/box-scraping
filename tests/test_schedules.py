"""Recurrence of the schedules (pure: no database)."""

from __future__ import annotations

from datetime import UTC, datetime

import pytest

from competitor_catalog.services.schedules import Recurrence, ScheduleError

PARIS = "Europe/Paris"


def utc(*args: int) -> datetime:
    return datetime(*args, tzinfo=UTC)


def take(recurrence: Recurrence, after: datetime, n: int) -> list[datetime]:
    out = []
    for at in recurrence.occurrences(after):
        out.append(at)
        if len(out) == n:
            break
    return out


def test_daily_at_a_local_time_follows_daylight_saving_time():
    rec = Recurrence(every=1, unit="days", at_time="03:00", starts_at=utc(2026, 3, 27), timezone=PARIS)
    # 03:00 Paris = 02:00 UTC in winter, 01:00 UTC from 29 March (summer time)
    assert take(rec, utc(2026, 3, 27), 3) == [utc(2026, 3, 27, 2), utc(2026, 3, 28, 2), utc(2026, 3, 29, 1)]
    assert rec.describe() == "every day at 03:00"


def test_time_skipped_by_the_spring_change_moves_one_hour_later():
    rec = Recurrence(every=1, unit="days", at_time="02:30", starts_at=utc(2026, 3, 28), timezone=PARIS)
    # 29 March 2026: 02:00 -> 03:00 in Paris; 02:30 does not exist -> 03:30 local = 01:30 UTC
    assert take(rec, utc(2026, 3, 29), 1) == [utc(2026, 3, 29, 1, 30)]


def test_every_two_days_counts_from_the_start_day():
    rec = Recurrence(every=2, unit="days", at_time="12:00", starts_at=utc(2026, 1, 1), timezone="UTC")
    assert take(rec, utc(2026, 1, 1, 13), 2) == [utc(2026, 1, 3, 12), utc(2026, 1, 5, 12)]


def test_weekly_on_several_weekdays_and_every_other_week():
    # 2026-01-05 is a Monday
    rec = Recurrence(every=1, unit="weeks", at_time="06:00", weekdays=(0, 3), starts_at=utc(2026, 1, 5), timezone="UTC")
    assert take(rec, utc(2026, 1, 5), 3) == [utc(2026, 1, 5, 6), utc(2026, 1, 8, 6), utc(2026, 1, 12, 6)]
    assert rec.describe() == "every week on Mon, Thu at 06:00"
    biweekly = Recurrence(
        every=2, unit="weeks", at_time="06:00", weekdays=(0,), starts_at=utc(2026, 1, 5), timezone="UTC"
    )
    assert take(biweekly, utc(2026, 1, 5), 2) == [utc(2026, 1, 5, 6), utc(2026, 1, 19, 6)]


def test_weekly_without_weekdays_uses_the_start_weekday():
    rec = Recurrence(every=1, unit="weeks", at_time="08:00", starts_at=utc(2026, 1, 7, 9), timezone="UTC")  # Wednesday
    assert take(rec, utc(2026, 1, 7, 9), 1) == [utc(2026, 1, 14, 8)]


def test_monthly_on_the_31st_uses_the_last_day_of_short_months():
    rec = Recurrence(
        every=1, unit="months", at_time="05:00", day_of_month=31, starts_at=utc(2026, 1, 1), timezone="UTC"
    )
    assert take(rec, utc(2026, 1, 1), 3) == [utc(2026, 1, 31, 5), utc(2026, 2, 28, 5), utc(2026, 3, 31, 5)]
    assert rec.describe() == "every month on day 31 at 05:00"


def test_hourly_is_aligned_on_the_start():
    rec = Recurrence(every=6, unit="hours", starts_at=utc(2026, 1, 1, 1, 15), timezone=PARIS)
    assert take(rec, utc(2026, 1, 1, 8), 2) == [utc(2026, 1, 1, 13, 15), utc(2026, 1, 1, 19, 15)]
    assert take(rec, utc(2025, 12, 1), 1) == [utc(2026, 1, 1, 1, 15)]
    assert rec.describe() == "every 6 hours"


def test_occurrences_stop_at_until_and_never_before_the_start():
    rec = Recurrence(every=1, unit="days", at_time="00:00", starts_at=utc(2026, 2, 1, 12), timezone="UTC")
    assert list(rec.occurrences(utc(2026, 1, 1), utc(2026, 2, 4))) == [
        utc(2026, 2, 2),
        utc(2026, 2, 3),
        utc(2026, 2, 4),
    ]
    assert rec.next_after(utc(2026, 2, 4)) == utc(2026, 2, 5)


@pytest.mark.parametrize(
    "kwargs",
    [
        {"every": 0, "unit": "days"},
        {"every": 1, "unit": "years"},
        {"every": 1, "unit": "days", "at_time": "25:00"},
        {"every": 1, "unit": "weeks", "weekdays": (7,)},
        {"every": 1, "unit": "days", "timezone": "Mars/Olympus"},
    ],
)
def test_invalid_recurrences_are_refused(kwargs):
    with pytest.raises(ScheduleError):
        Recurrence(starts_at=utc(2026, 1, 1), **kwargs)

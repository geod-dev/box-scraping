"""Recurring jobs set up in the console (Planning page), run by the worker.

A schedule says *what* (a task and its options, for one competitor) and *when*: every N
hours, days, weeks (on chosen weekdays) or months (on a day of the month), at a local time,
from a start date. The worker checks the due schedules at every pass (a few seconds) and
enqueues their job through the ordinary queue, so the one-job-per-competitor rule holds:

* the competitor is busy: the schedule waits (``waiting``) and is tried again at the next
  pass, until its next occurrence comes; that occurrence then replaces it (``skipped``);
* the job is refused for another reason (catalog required, not configured...): the
  occurrence is dropped (``refused``) and the message is kept on the schedule;
* the worker was stopped for a while: one job is enqueued for the missed occurrences, never
  one per missed occurrence.

Occurrences are computed in the schedule's time zone (daylight saving time included) and
stored in UTC.
"""

from __future__ import annotations

import calendar
import logging
from collections.abc import Iterator
from dataclasses import dataclass, field
from datetime import UTC, date, datetime, time, timedelta
from typing import Any
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from sqlalchemy import select
from sqlalchemy.orm import Session, sessionmaker

from competitor_catalog.core.config import CompetitorConfig
from competitor_catalog.db.models import SCHEDULE_UNITS, Competitor, JobSchedule
from competitor_catalog.db.session import transaction
from competitor_catalog.services import jobs
from competitor_catalog.services.runs import utcnow

log = logging.getLogger(__name__)

DEFAULT_TIMEZONE = "Europe/Paris"
MAX_SCAN_DAYS = 3 * 366  # how far ahead an occurrence is searched
MAX_OCCURRENCES = 500  # per schedule and timeline window


class ScheduleError(ValueError):
    """Invalid recurrence."""


@dataclass(frozen=True)
class Recurrence:
    every: int
    unit: str
    starts_at: datetime  # aware
    at_time: str | None = None  # "HH:MM"
    weekdays: tuple[int, ...] = field(default_factory=tuple)
    day_of_month: int | None = None
    timezone: str = DEFAULT_TIMEZONE

    def __post_init__(self) -> None:
        if self.unit not in SCHEDULE_UNITS:
            raise ScheduleError(f"unit must be one of {list(SCHEDULE_UNITS)}")
        if not isinstance(self.every, int) or self.every < 1 or self.every > 1000:
            raise ScheduleError("every must be an integer between 1 and 1000")
        if self.starts_at.tzinfo is None:
            raise ScheduleError("starts_at must have a time zone")
        try:
            ZoneInfo(self.timezone)
        except (ZoneInfoNotFoundError, ValueError):
            raise ScheduleError(f"unknown time zone {self.timezone!r}") from None
        if self.at_time is not None:
            parse_time(self.at_time)
        if any(not isinstance(d, int) or d < 0 or d > 6 for d in self.weekdays):
            raise ScheduleError("weekdays are 0 (Monday) to 6 (Sunday)")
        if self.day_of_month is not None and not 1 <= self.day_of_month <= 31:
            raise ScheduleError("day_of_month must be between 1 and 31")

    @classmethod
    def of(cls, schedule: JobSchedule) -> Recurrence:
        return cls(
            every=schedule.every,
            unit=schedule.unit,
            starts_at=schedule.starts_at,
            at_time=schedule.at_time,
            weekdays=tuple(sorted(set(schedule.weekdays or []))),
            day_of_month=schedule.day_of_month,
            timezone=schedule.timezone or DEFAULT_TIMEZONE,
        )

    @property
    def zone(self) -> ZoneInfo:
        return ZoneInfo(self.timezone)

    def local_start(self) -> datetime:
        return self.starts_at.astimezone(self.zone)

    def time_of_day(self) -> time:
        if self.at_time:
            return parse_time(self.at_time)
        start = self.local_start()
        return time(start.hour, start.minute)

    def describe(self) -> str:
        n = self.every
        at = f" at {self.time_of_day():%H:%M}"
        if self.unit == "hours":
            return "every hour" if n == 1 else f"every {n} hours"
        if self.unit == "days":
            return ("every day" if n == 1 else f"every {n} days") + at
        if self.unit == "weeks":
            names = ", ".join(calendar.day_abbr[d] for d in self._weekdays())
            return ("every week" if n == 1 else f"every {n} weeks") + f" on {names}" + at
        day = self.day_of_month or self.local_start().day
        return ("every month" if n == 1 else f"every {n} months") + f" on day {day}" + at

    def _weekdays(self) -> tuple[int, ...]:
        return self.weekdays or (self.local_start().weekday(),)

    # ------------------------------------------------------------------ occurrences
    def next_after(self, after: datetime) -> datetime | None:
        """First occurrence strictly after ``after`` (UTC), or None when none within 3 years."""
        return next(self.occurrences(after), None)

    def occurrences(self, after: datetime, until: datetime | None = None) -> Iterator[datetime]:
        """Occurrences strictly after ``after`` (and at or before ``until``), in UTC, in order."""
        if self.unit == "hours":
            yield from self._hourly(after, until)
            return
        zone = self.zone
        start = self.starts_at
        tod = self.time_of_day()
        first_day = max(start.astimezone(zone).date(), after.astimezone(zone).date() - timedelta(days=1))
        limit_day = first_day + timedelta(days=MAX_SCAN_DAYS)
        if until is not None:
            limit_day = min(limit_day, until.astimezone(zone).date() + timedelta(days=1))
        day = first_day
        while day <= limit_day:
            if self._day_matches(day):
                at = local_to_utc(day, tod, zone)
                if at >= start and at > after:
                    if until is not None and at > until:
                        return
                    yield at
            day += timedelta(days=1)

    def _hourly(self, after: datetime, until: datetime | None) -> Iterator[datetime]:
        step = timedelta(hours=self.every)
        start = self.starts_at.astimezone(UTC)
        if after < start:
            at = start
        else:
            at = start + step * ((after - start) // step + 1)
        end = until if until is not None else after + timedelta(days=MAX_SCAN_DAYS)
        while at <= end:
            if at > after:
                yield at
            at += step

    def _day_matches(self, day: date) -> bool:
        start = self.local_start().date()
        if self.unit == "days":
            return (day - start).days % self.every == 0
        if self.unit == "weeks":
            if day.weekday() not in self._weekdays():
                return False
            weeks = ((day - timedelta(days=day.weekday())) - (start - timedelta(days=start.weekday()))).days // 7
            return weeks % self.every == 0
        months = (day.year - start.year) * 12 + (day.month - start.month)
        if months % self.every:
            return False
        wanted = self.day_of_month or start.day
        return day.day == min(wanted, calendar.monthrange(day.year, day.month)[1])


def parse_time(value: str) -> time:
    try:
        hours, minutes = value.split(":")
        return time(int(hours), int(minutes))
    except (ValueError, AttributeError):
        raise ScheduleError(f"invalid time {value!r}: expected HH:MM") from None


def local_to_utc(day: date, tod: time, zone: ZoneInfo) -> datetime:
    """Local wall time -> UTC. A time skipped by the spring DST change moves forward one hour."""
    local = datetime.combine(day, tod, tzinfo=zone)
    roundtrip = local.astimezone(UTC).astimezone(zone)
    if roundtrip.replace(tzinfo=None) != local.replace(tzinfo=None):
        local = datetime.combine(day, tod, tzinfo=zone) + timedelta(hours=1)
    return local.astimezone(UTC)


# --------------------------------------------------------------------------- runtime


def refresh_next_run(schedule: JobSchedule, now: datetime | None = None) -> None:
    """Recompute ``next_run_at`` from now (after a creation, an edit or a re-enable)."""
    now = now or utcnow()
    schedule.next_run_at = Recurrence.of(schedule).next_after(now - timedelta(seconds=1)) if schedule.enabled else None


def _requested_by(schedule: JobSchedule) -> str:
    return f"schedule:{schedule.id}"


def enqueue_now(
    session: Session,
    schedule: JobSchedule,
    config: CompetitorConfig,
    *,
    matching: Any = None,
    requested_by: str | None = None,
):
    """Enqueue the schedule's job at once (the "Run now" button); raises JobRequestError."""
    competitor = session.get(Competitor, schedule.competitor_id)
    job = jobs.enqueue_job(
        session,
        competitor,
        config,
        schedule.task,
        dict(schedule.options or {}),
        requested_by=requested_by or _requested_by(schedule),
        matching=matching,
        schedule_id=schedule.id,
    )
    schedule.last_job_id = job.id
    schedule.last_run_at = utcnow()
    schedule.last_outcome = "enqueued"
    schedule.last_message = f"job #{job.id} enqueued"
    return job


def run_due_schedules(
    factory: sessionmaker[Session],
    configs: dict[str, CompetitorConfig],
    *,
    now: datetime | None = None,
    matching: Any = None,
) -> list[int]:
    """Enqueue the jobs of the due schedules; returns the ids of the jobs created."""
    now = now or utcnow()
    created: list[int] = []
    with transaction(factory) as session:
        due_ids = list(
            session.scalars(
                select(JobSchedule.id)
                .where(JobSchedule.enabled, JobSchedule.next_run_at.is_not(None), JobSchedule.next_run_at <= now)
                .order_by(JobSchedule.next_run_at, JobSchedule.id)
            )
        )
    for schedule_id in due_ids:
        try:
            with transaction(factory) as session:
                job_id = _run_one(session, schedule_id, configs, now, matching)
            if job_id is not None:
                created.append(job_id)
        except Exception:
            log.exception("schedule #%s could not be run", schedule_id)
    return created


def _run_one(
    session: Session, schedule_id: int, configs: dict[str, CompetitorConfig], now: datetime, matching: Any
) -> int | None:
    schedule = session.scalar(
        select(JobSchedule).where(JobSchedule.id == schedule_id).with_for_update(skip_locked=True)
    )
    if schedule is None or not schedule.enabled or schedule.next_run_at is None or schedule.next_run_at > now:
        return None  # another worker took it, or it changed meanwhile
    recurrence = Recurrence.of(schedule)
    following = recurrence.next_after(now)
    competitor = session.get(Competitor, schedule.competitor_id)
    config = configs.get(competitor.key)
    schedule.last_run_at = now
    if config is None:
        schedule.last_outcome, schedule.last_message = "refused", f"no configuration file for {competitor.key}"
        schedule.next_run_at = following
        return None
    try:
        job = jobs.enqueue_job(
            session,
            competitor,
            config,
            schedule.task,
            dict(schedule.options or {}),
            requested_by=_requested_by(schedule),
            matching=matching,
            schedule_id=schedule.id,
        )
    except jobs.JobRequestError as exc:
        if exc.code == "worker_busy":
            # Wait for the competitor to be free, until the next occurrence replaces this one.
            missed = recurrence.next_after(schedule.next_run_at)
            if missed is not None and missed <= now:
                schedule.last_outcome = "skipped"
                schedule.last_message = f"skipped: {competitor.key} stayed busy ({exc.message})"
                schedule.next_run_at = following
            else:
                schedule.last_outcome, schedule.last_message = "waiting", f"waiting: {exc.message}"
            return None
        schedule.last_outcome, schedule.last_message = "refused", f"{exc.code}: {exc.message}"
        schedule.next_run_at = following
        log.info("schedule #%s (%s) refused: %s", schedule.id, schedule.name, exc.message)
        return None
    schedule.last_job_id = job.id
    schedule.last_outcome, schedule.last_message = "enqueued", f"job #{job.id} enqueued"
    schedule.next_run_at = following
    log.info(
        "schedule #%s (%s): enqueued %s for %s (job #%s)", schedule.id, schedule.name, job.task, competitor.key, job.id
    )
    return job.id

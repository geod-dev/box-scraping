"""Recurring jobs (Planning page): schedules and the timeline of past and planned jobs."""

from __future__ import annotations

from datetime import datetime, timedelta
from typing import Annotated, Any

from fastapi import APIRouter, Depends, Query, Response
from sqlalchemy import or_, select
from sqlalchemy.orm import Session

from competitor_catalog.api import schemas, views
from competitor_catalog.api.deps import (
    ApiError,
    ConfigsDep,
    MatchingDep,
    SessionDep,
    competitor_or_404,
    not_found,
    require_api_key,
)
from competitor_catalog.api.routes.competitors import refusal
from competitor_catalog.core.config import CompetitorConfig
from competitor_catalog.db.models import Competitor, JobSchedule, WorkerJob
from competitor_catalog.matching.service import MatchingRuntime
from competitor_catalog.services import jobs as job_service
from competitor_catalog.services.estimates import estimate_job
from competitor_catalog.services.runs import utcnow
from competitor_catalog.services.schedules import MAX_OCCURRENCES, Recurrence, ScheduleError, refresh_next_run

router = APIRouter(prefix="/schedules", tags=["schedules"], dependencies=[Depends(require_api_key)])

UPCOMING = 5
MAX_WINDOW_DAYS = 120
RECURRENCE_FIELDS = ("every", "unit", "at_time", "weekdays", "day_of_month", "timezone", "starts_at")


def _recurrence(data: dict[str, Any]) -> Recurrence:
    try:
        return Recurrence(
            every=int(data["every"]),
            unit=data["unit"],
            starts_at=data.get("starts_at") or utcnow().replace(second=0, microsecond=0),
            at_time=data.get("at_time"),
            weekdays=tuple(sorted(set(data.get("weekdays") or []))),
            day_of_month=data.get("day_of_month"),
            timezone=data.get("timezone") or "Europe/Paris",
        )
    except ScheduleError as exc:
        raise ApiError(422, "invalid_schedule", str(exc)) from None


def _estimated_seconds(
    session: Session,
    schedule: JobSchedule,
    configs: dict[str, CompetitorConfig],
    matching: MatchingRuntime | None,
    cache: dict[int, float | None],
) -> float | None:
    if schedule.id in cache:
        return cache[schedule.id]
    config = configs.get(schedule.competitor.key)
    seconds = None
    if config is not None:
        try:
            seconds = estimate_job(
                session,
                schedule.competitor_id,
                config,
                schedule.task,
                dict(schedule.options or {}),
                matching_config=matching.config if matching else None,
            ).seconds
        except Exception:  # an estimate must never break the page
            seconds = None
    cache[schedule.id] = seconds
    return seconds


def schedule_out(
    session: Session,
    schedule: JobSchedule,
    configs: dict[str, CompetitorConfig],
    matching: MatchingRuntime | None,
    cache: dict[int, float | None] | None = None,
) -> schemas.ScheduleOut:
    recurrence = Recurrence.of(schedule)
    upcoming: list[datetime] = []
    if schedule.enabled and schedule.next_run_at is not None:
        upcoming = [schedule.next_run_at]
        for at in recurrence.occurrences(schedule.next_run_at):
            if len(upcoming) >= UPCOMING:
                break
            upcoming.append(at)
    last_job = session.get(WorkerJob, schedule.last_job_id) if schedule.last_job_id else None
    return schemas.ScheduleOut(
        id=schedule.id,
        name=schedule.name,
        competitor_id=schedule.competitor_id,
        competitor_key=schedule.competitor.key,
        competitor_name=schedule.competitor.name,
        task=schedule.task,
        task_label=job_service.TASK_LABELS.get(schedule.task, schedule.task),
        options=schedule.options or {},
        enabled=schedule.enabled,
        every=schedule.every,
        unit=schedule.unit,
        at_time=schedule.at_time,
        weekdays=list(schedule.weekdays or []),
        day_of_month=schedule.day_of_month,
        timezone=schedule.timezone,
        starts_at=schedule.starts_at,
        description=recurrence.describe(),
        next_run_at=schedule.next_run_at,
        upcoming=upcoming,
        last_run_at=schedule.last_run_at,
        last_outcome=schedule.last_outcome,
        last_message=schedule.last_message,
        last_job=views.job_out(last_job, schedule.competitor.key) if last_job else None,
        estimated_seconds=_estimated_seconds(session, schedule, configs, matching, cache if cache is not None else {}),
        created_by=schedule.created_by,
        created_at=schedule.created_at,
        updated_at=schedule.updated_at,
    )


def _schedule(session: Session, schedule_id: int) -> JobSchedule:
    schedule = session.get(JobSchedule, schedule_id)
    if schedule is None:
        raise not_found("schedule", schedule_id)
    return schedule


def _job_options(task: str, options: dict[str, Any]) -> dict[str, Any]:
    try:
        return job_service.normalize_options(task, options)
    except job_service.JobRequestError as exc:
        raise refusal(exc) from None


def _check_task(session: Session, competitor: Competitor, task: str, matching: MatchingRuntime | None) -> None:
    """The task must exist for this competitor (e.g. no shop export of a competitor that is not sold).
    Temporary refusals (busy, not configured yet) are accepted: they are reported at run time."""
    allowed = job_service.allowed_tasks(session, competitor, matching)
    if task not in allowed:
        raise ApiError(422, "task_unsupported", f"{competitor.key} has no {task} task")
    if allowed[task] in ("matching_reference",):
        raise ApiError(422, "task_unsupported", f"{competitor.key}: {task} is not possible ({allowed[task]})")


@router.get("", response_model=list[schemas.ScheduleOut], summary="List the recurring jobs")
def list_schedules(
    session: SessionDep,
    configs: ConfigsDep,
    matching: MatchingDep,
    competitor: Annotated[str | None, Query(description="competitor key")] = None,
):
    stmt = select(JobSchedule).order_by(JobSchedule.next_run_at.asc().nulls_last(), JobSchedule.id)
    if competitor:
        stmt = stmt.where(JobSchedule.competitor_id == competitor_or_404(session, competitor).id)
    return [schedule_out(session, s, configs, matching) for s in session.scalars(stmt)]


@router.post(
    "/preview",
    response_model=schemas.RecurrencePreviewOut,
    summary="The next occurrences of a recurrence (nothing is saved)",
)
def preview_recurrence(body: schemas.RecurrenceIn):
    recurrence = _recurrence(body.model_dump())
    now = utcnow()
    upcoming = []
    for at in recurrence.occurrences(now):
        upcoming.append(at)
        if len(upcoming) >= 8:
            break
    return schemas.RecurrencePreviewOut(description=recurrence.describe(), upcoming=upcoming)


@router.post(
    "",
    response_model=schemas.ScheduleOut,
    status_code=201,
    summary="Create a recurring job",
    responses={422: {"model": schemas.ErrorResponse}},
)
def create_schedule(body: schemas.ScheduleIn, session: SessionDep, configs: ConfigsDep, matching: MatchingDep):
    """The worker enqueues the job at each occurrence. A competitor busy at that time is waited
    for until the next occurrence; a refused job (e.g. not configured) is reported on the schedule."""
    competitor = competitor_or_404(session, body.competitor)
    task = body.job.task
    _check_task(session, competitor, task, matching)
    data = body.model_dump()
    recurrence = _recurrence(data)
    schedule = JobSchedule(
        name=body.name.strip(),
        competitor_id=competitor.id,
        task=task,
        options=_job_options(task, body.job.options.model_dump()),
        enabled=body.enabled,
        every=recurrence.every,
        unit=recurrence.unit,
        at_time=recurrence.at_time,
        weekdays=list(recurrence.weekdays),
        day_of_month=recurrence.day_of_month,
        timezone=recurrence.timezone,
        starts_at=recurrence.starts_at,
        created_by=body.created_by,
    )
    session.add(schedule)
    session.flush()
    refresh_next_run(schedule)
    session.commit()
    session.refresh(schedule)
    return schedule_out(session, schedule, configs, matching)


@router.get("/timeline", response_model=schemas.TimelineOut, summary="Past jobs and planned runs in a window")
def timeline(
    session: SessionDep,
    configs: ConfigsDep,
    matching: MatchingDep,
    start: Annotated[datetime | None, Query(description="default: 7 days ago")] = None,
    end: Annotated[datetime | None, Query(description="default: 14 days ahead")] = None,
):
    """``jobs``: every job that existed in the window (created before its end, finished after its
    start or still active). ``planned``: occurrences of the enabled schedules between now and the
    end of the window, with the estimated duration of one run."""
    now = utcnow()
    start = start or now - timedelta(days=7)
    end = end or now + timedelta(days=14)
    if end <= start:
        raise ApiError(422, "invalid_window", "end must be after start")
    if end - start > timedelta(days=MAX_WINDOW_DAYS):
        raise ApiError(422, "invalid_window", f"the window is at most {MAX_WINDOW_DAYS} days")
    jobs = session.scalars(
        select(WorkerJob)
        .where(
            WorkerJob.created_at <= end,
            or_(WorkerJob.finished_at.is_(None), WorkerJob.finished_at >= start),
        )
        .order_by(WorkerJob.created_at)
        .limit(2000)
    ).all()
    schedules = list(session.scalars(select(JobSchedule).order_by(JobSchedule.id)))
    cache: dict[int, float | None] = {}
    planned: list[schemas.TimelineOccurrence] = []
    for schedule in schedules:
        if not schedule.enabled or schedule.next_run_at is None or schedule.next_run_at > end:
            continue
        seconds = _estimated_seconds(session, schedule, configs, matching, cache)
        first = max(schedule.next_run_at, start)
        times = [schedule.next_run_at] if schedule.next_run_at >= start else []
        for at in Recurrence.of(schedule).occurrences(first, end):
            if len(times) >= MAX_OCCURRENCES:
                break
            times.append(at)
        planned += [schemas.TimelineOccurrence(schedule_id=schedule.id, at=t, estimated_seconds=seconds) for t in times]
    return schemas.TimelineOut(
        start=start,
        end=end,
        now=now,
        jobs=views.jobs_out(session, jobs),
        planned=sorted(planned, key=lambda p: p.at),
        schedules=[schedule_out(session, s, configs, matching, cache) for s in schedules],
    )


@router.get("/{schedule_id}", response_model=schemas.ScheduleOut, summary="One recurring job")
def get_schedule(schedule_id: int, session: SessionDep, configs: ConfigsDep, matching: MatchingDep):
    return schedule_out(session, _schedule(session, schedule_id), configs, matching)


@router.patch(
    "/{schedule_id}",
    response_model=schemas.ScheduleOut,
    summary="Change a recurring job (pause it with enabled=false)",
    responses={422: {"model": schemas.ErrorResponse}},
)
def update_schedule(
    schedule_id: int, body: schemas.SchedulePatch, session: SessionDep, configs: ConfigsDep, matching: MatchingDep
):
    schedule = _schedule(session, schedule_id)
    changes = body.model_dump(exclude_unset=True)
    if "job" in changes and body.job is not None:
        _check_task(session, schedule.competitor, body.job.task, matching)
        schedule.task = body.job.task
        schedule.options = _job_options(body.job.task, body.job.options.model_dump())
    if changes.get("name"):
        schedule.name = changes["name"].strip()
    if "enabled" in changes and changes["enabled"] is not None:
        schedule.enabled = changes["enabled"]
    if any(f in changes for f in RECURRENCE_FIELDS):
        current = {f: getattr(schedule, f) for f in RECURRENCE_FIELDS}
        current.update({f: changes[f] for f in RECURRENCE_FIELDS if f in changes})
        if current["every"] is None or current["unit"] is None:
            raise ApiError(422, "invalid_schedule", "every and unit cannot be empty")
        recurrence = _recurrence(current)
        schedule.every, schedule.unit = recurrence.every, recurrence.unit
        schedule.at_time, schedule.weekdays = recurrence.at_time, list(recurrence.weekdays)
        schedule.day_of_month, schedule.timezone = recurrence.day_of_month, recurrence.timezone
        schedule.starts_at = recurrence.starts_at
    schedule.updated_at = utcnow()
    refresh_next_run(schedule)
    if not schedule.enabled:
        schedule.last_outcome = schedule.last_outcome if schedule.last_outcome != "waiting" else None
    session.commit()
    session.refresh(schedule)
    return schedule_out(session, schedule, configs, matching)


@router.delete("/{schedule_id}", status_code=204, summary="Delete a recurring job (its past jobs are kept)")
def delete_schedule(schedule_id: int, session: SessionDep):
    session.delete(_schedule(session, schedule_id))
    session.commit()
    return Response(status_code=204)


@router.post(
    "/{schedule_id}/run",
    response_model=schemas.JobOut,
    status_code=202,
    summary="Run the job of a schedule now (the next occurrences stay as planned)",
    responses={409: {"model": schemas.ErrorResponse}},
)
def run_schedule_now(schedule_id: int, session: SessionDep, configs: ConfigsDep, matching: MatchingDep):
    from competitor_catalog.services.schedules import enqueue_now

    schedule = _schedule(session, schedule_id)
    config = configs.get(schedule.competitor.key)
    if config is None:
        raise ApiError(409, "competitor_not_configured", f"no configuration file for {schedule.competitor.key}")
    try:
        job = enqueue_now(session, schedule, config, matching=matching, requested_by=f"schedule:{schedule.id} (now)")
    except job_service.JobRequestError as exc:
        raise refusal(exc) from None
    session.commit()
    return views.job_out(job, schedule.competitor.key)

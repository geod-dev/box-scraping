"""The worker process (``catalog-scraper worker``): executes the jobs requested through the API.

* polls ``worker_jobs`` for queued jobs and claims them atomically (``SKIP LOCKED``);
* each job runs in its own thread with its own fetcher and rate limiter; the database
  guarantees at most one active job per competitor, so a site is never crawled twice
  in parallel, while different competitors can run at the same time;
* writes a heartbeat (``service_heartbeats``) so the API can tell whether the worker is up;
* on SIGTERM/SIGINT (redeploy, ``docker stop``) running jobs stop at the next page and are
  closed as ``interrupted``; at start-up, jobs left running by a killed process are closed
  the same way, then the interrupted jobs are restarted where they stopped
  (``WORKER_AUTO_RESUME``, default true; see :func:`jobs.auto_resume_interrupted`). Apart from
  that, nothing runs unless asked.
"""

from __future__ import annotations

import logging
import os
import signal
import socket
import threading
import time
import uuid
from dataclasses import dataclass
from datetime import timedelta

from sqlalchemy import update
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.orm import Session, sessionmaker

from competitor_catalog.core.config import CompetitorConfig, load_competitor_configs
from competitor_catalog.db import repositories as repo
from competitor_catalog.db.migrate import schema_is_newer
from competitor_catalog.db.models import ServiceHeartbeat, WorkerJob
from competitor_catalog.db.session import transaction
from competitor_catalog.matching.service import MatchingRuntime
from competitor_catalog.services import jobs, schedules
from competitor_catalog.services.runs import abort_stale_runs, utcnow

log = logging.getLogger(__name__)

HEARTBEAT_NAME = "worker"


@dataclass(frozen=True)
class DispatcherConfig:
    poll_seconds: float = 3.0
    max_concurrent_jobs: int = 4
    # Every tick refreshes the heartbeat of the jobs this worker runs: a job without heartbeat
    # for this long belongs to a worker that is gone (killed, crashed).
    stale_job_after: timedelta = timedelta(minutes=2)
    # Below the stop grace period of the container (docker-compose: 90 s), for all jobs together.
    shutdown_grace_seconds: float = 75.0
    auto_resume: bool = False  # restart jobs interrupted by a worker restart (env default: true)

    @classmethod
    def from_env(cls) -> DispatcherConfig:
        return cls(
            poll_seconds=float(os.environ.get("WORKER_POLL_SECONDS", "3")),
            max_concurrent_jobs=int(os.environ.get("WORKER_MAX_CONCURRENT_JOBS", "4")),
            stale_job_after=timedelta(minutes=float(os.environ.get("STALE_JOB_MINUTES", "2"))),
            shutdown_grace_seconds=float(os.environ.get("WORKER_SHUTDOWN_GRACE_SECONDS", "75")),
            auto_resume=os.environ.get("WORKER_AUTO_RESUME", "true").strip().lower() in ("1", "true", "yes", "on"),
        )


class Dispatcher:
    def __init__(
        self,
        factory: sessionmaker[Session],
        config_dir,
        fetcher_factory: jobs.FetcherFactory,
        config: DispatcherConfig | None = None,
        *,
        write_interval: float = 2.0,
        pause_poll_seconds: float = 2.0,
        matching: MatchingRuntime | None = None,
    ):
        self.matching = matching
        self.pause_poll_seconds = pause_poll_seconds
        self.factory = factory
        self.config_dir = config_dir
        self.fetcher_factory = fetcher_factory
        self.config = config or DispatcherConfig()
        self.write_interval = write_interval
        self.instance = f"{socket.gethostname()}:{os.getpid()}:{uuid.uuid4().hex[:6]}"
        self.stop_event = threading.Event()
        self.threads: dict[int, threading.Thread] = {}
        self.configs: dict[str, CompetitorConfig] = {}
        self.started_at = utcnow()
        self.outdated = False  # a newer release migrated the database: start nothing more

    # ------------------------------------------------------------------ lifecycle
    def startup(self) -> None:
        self.reload_configs()
        # Only the jobs of a worker that is gone: during a deploy the previous worker may still
        # be finishing its jobs, and it keeps their heartbeat fresh until it stops.
        closed = jobs.interrupt_orphan_jobs(self.factory, self.instance, stale_after=self.config.stale_job_after)
        if closed:
            log.warning("closed %d job(s) left running by a previous worker process: %s", len(closed), closed)
        runs = abort_stale_runs(self.factory, self.config.stale_job_after)
        if runs:
            log.warning("closed %d scrape run(s) left running", runs)
        self.resume_interrupted()
        self.heartbeat()
        log.info("worker %s ready: max %d concurrent jobs", self.instance, self.config.max_concurrent_jobs)

    def reload_configs(self) -> None:
        self.configs = load_competitor_configs(self.config_dir)
        with transaction(self.factory) as session:
            for config in self.configs.values():
                repo.upsert_competitor(session, config)

    def tick(self) -> list[int]:
        """One scheduling pass; returns the ids of the jobs started."""
        ended = []
        for job_id, thread in list(self.threads.items()):
            if not thread.is_alive():
                thread.join()
                del self.threads[job_id]
                ended.append(job_id)
        if ended:
            jobs.fail_unclosed_jobs(self.factory, self.instance, ended)
        self.heartbeat()
        stale = jobs.interrupt_orphan_jobs(self.factory, self.instance, stale_after=self.config.stale_job_after)
        if stale:
            log.warning("closed %d stale job(s) of another worker instance: %s", len(stale), stale)
            self.resume_interrupted()
        if self.stop_event.is_set():
            return []
        if self.schema_outdated():
            return []
        schedules.run_due_schedules(self.factory, self.configs, matching=self.matching)
        started = jobs.claim_jobs(self.factory, self.instance, self.config.max_concurrent_jobs - len(self.threads))
        for job_id in started:
            thread = threading.Thread(target=self._run, args=(job_id,), name=f"job-{job_id}", daemon=True)
            self.threads[job_id] = thread
            thread.start()
            log.info("started job #%s", job_id)
        return started

    def schema_outdated(self) -> bool:
        """During a deploy the old worker keeps running while the new release migrates the
        database: it then finishes its running jobs but claims no new one."""
        if not self.outdated:
            with transaction(self.factory) as session:
                self.outdated = schema_is_newer(session)
            if self.outdated:
                log.warning("the database schema is newer than this worker: no new job will be started")
        return self.outdated

    def resume_interrupted(self) -> list[int]:
        if not self.config.auto_resume:
            return []
        created = jobs.auto_resume_interrupted(self.factory, self.configs, self.matching)
        if created:
            log.warning("resumed %d interrupted job(s) automatically: %s", len(created), created)
        return created

    def _run(self, job_id: int) -> None:
        status = jobs.run_job(
            self.factory,
            job_id,
            self.configs,
            self.fetcher_factory,
            self.stop_event,
            write_interval=self.write_interval,
            pause_poll_seconds=self.pause_poll_seconds,
            matching=self.matching,
        )
        log.info("job #%s finished: %s", job_id, status)

    def heartbeat(self) -> None:
        now = utcnow()
        details = {"running_jobs": sorted(self.threads), "schema_outdated": self.outdated}
        with transaction(self.factory) as session:
            if self.threads:  # liveness of the running jobs, whatever they are doing
                session.execute(
                    update(WorkerJob)
                    .where(
                        WorkerJob.id.in_(list(self.threads)),
                        WorkerJob.claimed_by == self.instance,
                        WorkerJob.status.in_(("running", "paused")),
                    )
                    .values(heartbeat_at=now)
                )
            session.execute(
                insert(ServiceHeartbeat)
                .values(
                    name=HEARTBEAT_NAME,
                    instance=self.instance,
                    started_at=self.started_at,
                    heartbeat_at=now,
                    details=details,
                )
                .on_conflict_do_update(
                    index_elements=["name"],
                    set_={
                        "instance": self.instance,
                        "started_at": self.started_at,
                        "heartbeat_at": now,
                        "details": details,
                    },
                )
            )

    def run_forever(self) -> None:  # pragma: no cover - I/O loop
        def stop(signum, _frame):
            log.warning("signal %s received: stopping running jobs at the next page", signum)
            self.stop_event.set()

        signal.signal(signal.SIGTERM, stop)
        signal.signal(signal.SIGINT, stop)
        self.startup()
        while not self.stop_event.is_set():
            try:
                self.tick()
            except Exception:
                log.exception("worker tick failed")
            self.stop_event.wait(self.config.poll_seconds)
        self.shutdown()

    def shutdown(self) -> None:
        self.stop_event.set()
        deadline = time.monotonic() + self.config.shutdown_grace_seconds  # shared by all jobs
        for job_id, thread in list(self.threads.items()):
            thread.join(max(0.0, deadline - time.monotonic()))
            if thread.is_alive():
                log.error("job #%s did not stop within the grace period", job_id)
        log.info("worker stopped")

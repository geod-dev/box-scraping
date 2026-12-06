from datetime import timedelta

import pytest

from competitor_catalog.db import repositories as repo
from competitor_catalog.db.models import ScrapeRun, WorkerJob
from competitor_catalog.db.session import transaction
from competitor_catalog.services.runs import abort_stale_runs, utcnow
from tests.test_engine_db import TOY_CONFIG

pytestmark = pytest.mark.db


def test_stale_runs_are_closed_unless_a_live_job_owns_them(factory):
    now = utcnow()
    with transaction(factory) as s:
        cid = repo.upsert_competitor(s, TOY_CONFIG).id

        def running(minutes_ago: int) -> ScrapeRun:
            run = ScrapeRun(
                competitor_id=cid,
                operation="catalog_discovery",
                status="running",
                full_scope=True,
                started_at=now - timedelta(minutes=30),
                heartbeat_at=now - timedelta(minutes=minutes_ago),
            )
            s.add(run)
            s.flush()
            return run

        running(1)  # fresh heartbeat
        running(10)  # a killed CLI run
        owned = running(10)  # the run of a job that is still running
        s.add(WorkerJob(competitor_id=cid, task="catalog_sync", status="running", scrape_run_id=owned.id))

    assert abort_stale_runs(factory, timedelta(minutes=30)) == 0
    assert abort_stale_runs(factory, timedelta(minutes=2)) == 1
    with transaction(factory) as s:
        assert s.query(ScrapeRun).filter_by(status="running").count() == 2

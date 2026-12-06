"""Recurring jobs (worker + API) and the pricing rule / shop price update (API + worker job)."""

from __future__ import annotations

from datetime import timedelta
from decimal import Decimal

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select, text

from competitor_catalog.api.main import create_app
from competitor_catalog.db import repositories as repo
from competitor_catalog.db.models import JobSchedule, Product, ProductMatch, ShopPrice, WorkerJob
from competitor_catalog.db.session import transaction
from competitor_catalog.services import jobs, schedules, shop_export
from competitor_catalog.services.runs import utcnow
from competitor_catalog.settings import Settings
from competitor_catalog.shopware import stable_id
from tests.test_jobs_db import Env
from tests.test_shop_export_db import (  # noqa: F401 - fixtures
    CONFIG,
    FakeShop,
    config_dir,
    product,
    run,
    setup,
    shop_credentials,
)

pytestmark = pytest.mark.db


@pytest.fixture
def client(factory, config_dir):  # noqa: F811
    settings = Settings(
        database_url=None,
        scrapedo_api_key=None,
        competitor_config_dir=config_dir,
        log_level="INFO",
        html_archive_dir=None,
    )
    app = create_app(settings, factory, api_key="k", auth_disabled=False)
    with TestClient(app, headers={"X-API-Key": "k"}) as c:
        yield c


def add_competitor_offer(factory, ref: str, price: str, *, status: str = "validated") -> None:
    """A product of the 'plain' competitor, priced, associated with the toy product ``ref``."""
    with transaction(factory) as s:
        plain = repo.get_competitor(s, "plain")
        target = s.scalar(select(Product).where(Product.catalog_reference == ref))
        offer = product(plain.id, None, f"P-{ref}")
        s.add(offer)
        s.flush()
        s.execute(
            text(
                "INSERT INTO scrape_observations (product_id, capture_id, observed_at, price, currency, price_basis,"
                " price_unit_quantity, tax_mode, min_quantity) VALUES (:p, gen_random_uuid(), now(), :price, 'EUR',"
                " 'unit', 1, 'excl_tax', 1)"
            ),
            {"p": offer.id, "price": Decimal(price)},
        )
        s.add(ProductMatch(competitor_id=plain.id, product_id=offer.id, status=status, antalis_product_id=target.id))


# --------------------------------------------------------------------------- pricing


def test_pricing_settings_and_preview(factory, config_dir, client):  # noqa: F811
    setup(factory, config_dir)
    add_competitor_offer(factory, "A1", "0.90")

    settings = client.get("/api/v1/pricing/settings").json()
    assert settings["reference"] == "cheapest" and settings["updated_at"] is None
    assert settings["reference_competitor"] == "toy"
    assert settings["competitors_available"] == [{"key": "plain", "name": "Plain competitor"}]

    preview = client.post("/api/v1/pricing/preview", json={}).json()
    assert preview["summary"]["products"] == 2  # A1, A2 (OLD is missing)
    a1 = next(q for q in preview["items"] if q["reference"] == "A1")
    assert a1["list_price"] == "0.8100" and a1["cost_source"] == "list"
    # cheapest 0.90 - 3 % = 0.873 < cost (0.81) + 10 % = 0.891: raised to the floor, rounded up
    assert a1["rule"] == "min_margin" and a1["price"] == "0.9000"
    assert a1["offers"][0]["used"] is True
    a2 = next(q for q in preview["items"] if q["reference"] == "A2")
    assert a2["rule"] == "no_price"

    draft = {"list_discount_percent": "20", "adjust_percent": "-2"}
    preview = client.post("/api/v1/pricing/preview", json={"settings": draft, "rule": "competitor"}).json()
    assert preview["total"] == 1
    assert preview["items"][0]["price"] == "0.8800"  # 0.90 - 2 % = 0.882, rounded; cost 0.648
    assert client.get("/api/v1/pricing/settings").json()["adjust_percent"] == "-3"  # nothing saved

    saved = client.put("/api/v1/pricing/settings", json={**draft, "updated_by": "Lucas"}).json()
    assert saved["adjust_percent"] == "-2" and saved["updated_by"] == "Lucas"
    assert client.post("/api/v1/pricing/preview", json={"search": "a1"}).json()["items"][0]["price"] == "0.8800"

    bad = client.put("/api/v1/pricing/settings", json={"min_margin_percent": "20", "max_margin_percent": "5"})
    assert bad.status_code == 422 and bad.json()["error"]["code"] == "invalid_pricing"


def test_pricing_formula_preview_and_validation(factory, config_dir, client):  # noqa: F811
    setup(factory, config_dir)
    add_competitor_offer(factory, "A1", "0.90")

    formula = {"mode": "formula", "formula": "round_to(plain * 0.98, 0.05)", "list_discount_percent": "20"}
    preview = client.post("/api/v1/pricing/preview", json={"settings": formula, "search": "A1"}).json()
    a1 = preview["items"][0]
    assert a1["rule"] == "formula" and a1["price"] == "0.9000"  # 0.882 -> 0.90
    assert a1["explanation"] == "formula = 0.90 (with plain 0.90)"
    assert preview["summary"]["by_rule"]["formula"] == 1

    for source, message in (("plian * 2", "unknown variable plian"), ("cost **", "syntax error")):
        bad = client.post("/api/v1/pricing/preview", json={"settings": {**formula, "formula": source}})
        assert bad.status_code == 422 and message in bad.json()["error"]["message"]
    saved = client.put("/api/v1/pricing/settings", json=formula).json()
    assert saved["mode"] == "formula" and saved["formula"] == "round_to(plain * 0.98, 0.05)"


def test_shop_price_update_job_pushes_changed_prices_only(factory, config_dir, monkeypatch, client):  # noqa: F811
    competitor_id = setup(factory, config_dir)
    add_competitor_offer(factory, "A1", "0.90")
    client.put("/api/v1/pricing/settings", json={"list_discount_percent": "20"})
    shop = FakeShop()
    run(factory, competitor_id, shop, references=["A1"])  # only A1 is in the shop
    monkeypatch.setattr(shop_export, "make_client", lambda config: shop)

    env = Env(factory, config_dir)
    with transaction(factory) as s:
        competitor = repo.get_competitor(s, "toy")
        assert jobs.allowed_tasks(s, competitor)["shop_price_update"] is None
        assert "shop_price_update" not in jobs.allowed_tasks(s, repo.get_competitor(s, "plain"))
        job = jobs.enqueue_job(s, competitor, env.configs["toy"], "shop_price_update", {})
        assert job.estimate["products"] == 2 and job.estimate["credits"] == 0
        job_id = job.id
    assert env.run_all() == [job_id]
    job = env.job(job_id)
    assert job.status == "succeeded", job.error
    assert job.counters["prices_updated"] == 1
    assert job.counters["products_without_price"] == 1  # A2: no price at all
    product_row = shop.table("product")[stable_id("product", "A1")]
    assert product_row["price"][0]["net"] == pytest.approx(0.87)  # 0.90 - 3 % = 0.873, rounded
    assert product_row["price"][0]["gross"] == pytest.approx(1.044)
    with transaction(factory) as s:
        sent = s.scalars(select(ShopPrice)).all()
        assert [(r.net_price, r.rule, r.job_id) for r in sent] == [(Decimal("0.8700"), "competitor", job_id)]

    # nothing changed: nothing sent; force: sent again
    syncs = len(shop.syncs)
    second = env.enqueue("shop_price_update")
    env.run_all()
    assert env.job(second).counters["prices_unchanged"] == 1 and len(shop.syncs) == syncs
    preview = client.post("/api/v1/pricing/preview", json={"search": "A1"}).json()
    assert preview["items"][0]["shop_price"] == "0.8700" and preview["summary"]["changes"] == 0
    forced = env.enqueue("shop_price_update", {"force": True})
    env.run_all()
    assert env.job(forced).counters["prices_updated"] == 1


# --------------------------------------------------------------------------- schedules


def test_schedules_api_and_timeline(factory, config_dir, client):  # noqa: F811
    setup(factory, config_dir)
    preview = client.post(
        "/api/v1/schedules/preview", json={"every": 1, "unit": "weeks", "weekdays": [0, 3], "at_time": "03:00"}
    ).json()
    assert preview["description"] == "every week on Mon, Thu at 03:00" and len(preview["upcoming"]) == 8

    body = {
        "name": "Nightly prices",
        "competitor": "toy",
        "job": {"task": "price_refresh", "options": {"skip_fresh_hours": 12}},
        "every": 1,
        "unit": "days",
        "at_time": "02:00",
        "created_by": "Lucas",
    }
    created = client.post("/api/v1/schedules", json=body)
    assert created.status_code == 201, created.text
    schedule = created.json()
    assert schedule["description"] == "every day at 02:00"
    assert schedule["options"]["skip_fresh_hours"] == 12
    assert schedule["next_run_at"] is not None and len(schedule["upcoming"]) == 5
    assert schedule["estimated_seconds"] is not None

    refused = client.post("/api/v1/schedules", json={**body, "competitor": "plain", "job": {"task": "shop_export"}})
    assert refused.status_code == 422 and refused.json()["error"]["code"] == "task_unsupported"
    invalid = client.post("/api/v1/schedules", json={**body, "job": {"task": "price_refresh", "options": {"x": 1}}})
    assert invalid.status_code == 422

    timeline = client.get("/api/v1/schedules/timeline").json()
    assert len(timeline["planned"]) == 14 and timeline["planned"][0]["schedule_id"] == schedule["id"]
    assert [s["name"] for s in timeline["schedules"]] == ["Nightly prices"]

    paused = client.patch(f"/api/v1/schedules/{schedule['id']}", json={"enabled": False}).json()
    assert paused["next_run_at"] is None and paused["upcoming"] == []
    assert client.get("/api/v1/schedules/timeline").json()["planned"] == []
    edited = client.patch(
        f"/api/v1/schedules/{schedule['id']}", json={"enabled": True, "unit": "hours", "every": 6}
    ).json()
    assert edited["description"] == "every 6 hours" and edited["next_run_at"] is not None

    now = client.post(f"/api/v1/schedules/{schedule['id']}/run")
    assert now.status_code == 202, now.text
    assert now.json()["schedule_id"] == schedule["id"] and now.json()["task"] == "price_refresh"
    again = client.post(f"/api/v1/schedules/{schedule['id']}/run")
    assert again.status_code == 409 and again.json()["error"]["code"] == "worker_busy"
    detail = client.get(f"/api/v1/schedules/{schedule['id']}").json()
    assert detail["last_job"]["id"] == now.json()["id"] and detail["last_outcome"] == "enqueued"

    assert client.delete(f"/api/v1/schedules/{schedule['id']}").status_code == 204
    assert client.get(f"/api/v1/schedules/{schedule['id']}").status_code == 404
    with transaction(factory) as s:
        assert s.get(WorkerJob, now.json()["id"]).schedule_id is None  # the job is kept


def make_schedule(factory, task="price_refresh", competitor="toy", **fields) -> int:
    with transaction(factory) as s:
        schedule = JobSchedule(
            name=f"{task} schedule",
            competitor_id=repo.get_competitor(s, competitor).id,
            task=task,
            options=jobs.normalize_options(task, {}),
            every=1,
            unit="days",
            at_time="03:00",
            timezone="UTC",
            starts_at=utcnow() - timedelta(days=10),
            **fields,
        )
        s.add(schedule)
        s.flush()
        return schedule.id


def set_due(factory, schedule_id, ago: timedelta) -> None:
    with transaction(factory) as s:
        s.get(JobSchedule, schedule_id).next_run_at = utcnow() - ago


def schedule(factory, schedule_id) -> JobSchedule:
    with transaction(factory) as s:
        return s.get(JobSchedule, schedule_id)


def test_worker_enqueues_due_schedules_waits_skips_and_reports_refusals(factory, config_dir, monkeypatch):  # noqa: F811
    setup(factory, config_dir)
    env = Env(factory, config_dir)
    sid = make_schedule(factory)
    assert env.dispatcher.tick() == []  # next_run_at not set yet: nothing due

    set_due(factory, sid, timedelta(minutes=1))
    created = schedules.run_due_schedules(factory, env.configs)
    assert len(created) == 1
    job = env.job(created[0])
    assert (job.task, job.schedule_id, job.requested_by) == ("price_refresh", sid, f"schedule:{sid}")
    first = schedule(factory, sid)
    assert first.last_outcome == "enqueued" and first.last_job_id == job.id
    assert first.next_run_at > utcnow() and first.next_run_at.hour == 3

    # the competitor is busy (its job is still queued): the schedule waits...
    set_due(factory, sid, timedelta(minutes=1))
    assert schedules.run_due_schedules(factory, env.configs) == []
    waiting = schedule(factory, sid)
    assert waiting.last_outcome == "waiting" and waiting.next_run_at < utcnow()
    # ... until the next occurrence has passed too: this one is skipped
    set_due(factory, sid, timedelta(days=1, hours=1))
    assert schedules.run_due_schedules(factory, env.configs) == []
    skipped = schedule(factory, sid)
    assert skipped.last_outcome == "skipped" and skipped.next_run_at > utcnow()

    # a refusal (shop not configured) drops the occurrence and keeps the message
    with transaction(factory) as s:
        s.get(WorkerJob, job.id).status = "cancelled"
    other = make_schedule(factory, task="shop_price_update")
    set_due(factory, other, timedelta(minutes=1))
    monkeypatch.delenv("SHOPWARE_CLIENT_SECRET")
    assert schedules.run_due_schedules(factory, env.configs) == []
    refused = schedule(factory, other)
    assert refused.last_outcome == "refused" and "shop_export_not_configured" in refused.last_message
    assert refused.next_run_at > utcnow()

    # a disabled schedule never runs
    with transaction(factory) as s:
        s.get(JobSchedule, sid).enabled = False
    set_due(factory, sid, timedelta(minutes=1))
    assert schedules.run_due_schedules(factory, env.configs) == []

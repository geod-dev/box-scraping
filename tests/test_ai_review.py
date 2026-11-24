"""Jev (TypeSafe) review of matches: decision rule, client, runner, job and API (fake Jev)."""

from __future__ import annotations

import json
from decimal import Decimal

import httpx
import pytest
import yaml
from fastapi.testclient import TestClient
from sqlalchemy import select

from competitor_catalog.api.main import create_app
from competitor_catalog.core.config import load_competitor_configs
from competitor_catalog.db import repositories as repo
from competitor_catalog.db.models import ProductMatch, ProductMatchCandidate, ProductMatchEvent, WorkerJob
from competitor_catalog.db.session import transaction
from competitor_catalog.matching import ai_review
from competitor_catalog.matching.ai_review import AiReviewError, AiReviewOptions, AiReviewRun, JevClient, decide
from competitor_catalog.services import jobs
from competitor_catalog.settings import Settings
from tests.matching_fakes import Runtime, add_competitor, add_product
from tests.test_jobs_db import TOY_YAML

OPTIONS = {"candidate_1": 11, "candidate_2": 12}


def answers(choice: str, p: float, any_match: float) -> dict:
    probabilities = {"candidate_1": 0.0, "candidate_2": 0.0, "none": 0.0} | {choice: p}
    return {
        "decision": {"type": "choice", "choice": choice, "confidence": p, "probabilities": probabilities},
        "any_match": {"type": "noul", "noul": any_match},
    }


# --------------------------------------------------------------------------- decision rule


def test_decide_validates_only_when_both_answers_are_certain():
    verdict = decide(answers("candidate_2", 0.95, 0.93), OPTIONS, 0.9)
    assert (verdict.action, verdict.antalis_product_id) == ("validate", 12)
    assert decide(answers("candidate_2", 0.95, 0.5), OPTIONS, 0.9).action == "undecided"
    assert decide(answers("candidate_2", 0.8, 0.99), OPTIONS, 0.9).action == "undecided"
    assert decide(answers("candidate_2", 0.8, 0.99), OPTIONS, 0.75).action == "validate"


def test_decide_rejects_only_when_none_is_certain():
    assert decide(answers("none", 0.97, 0.04), OPTIONS, 0.9).action == "reject"
    assert decide(answers("none", 0.97, 0.3), OPTIONS, 0.9).action == "undecided"
    assert decide({}, OPTIONS, 0.9).action == "undecided"


# --------------------------------------------------------------------------- client


def _client(handler, **kw) -> JevClient:
    return JevClient("key-123", transport=httpx.MockTransport(handler), retry_pause_seconds=0, **kw)


def test_client_sends_bearer_model_state_and_questions():
    seen = {}

    def handler(request: httpx.Request) -> httpx.Response:
        seen["auth"] = request.headers["authorization"]
        seen["body"] = json.loads(request.content)
        return httpx.Response(
            200, json={"answers": answers("none", 0.9, 0.1), "usage": {"input_tokens": 10, "output_tokens": 2}}
        )

    client = _client(handler, model="jev-latest")
    result = client.ask({"x": 1}, {"q": {"type": "noul", "instructions": "?"}})
    assert result["decision"]["choice"] == "none"
    assert seen["auth"] == "Bearer key-123"
    assert seen["body"] == {
        "model": "jev-latest",
        "state": {"x": 1},
        "questions": {"q": {"type": "noul", "instructions": "?"}},
    }
    assert (client.requests, client.input_tokens, client.output_tokens) == (1, 10, 2)


def test_client_retries_rate_limits_and_stops_on_bad_key():
    calls = []

    def busy_then_ok(request):
        calls.append(1)
        return httpx.Response(429) if len(calls) < 3 else httpx.Response(200, json={"answers": {}})

    assert _client(busy_then_ok).ask("s", {}) == {}
    assert len(calls) == 3
    with pytest.raises(AiReviewError) as exc:
        _client(lambda r: httpx.Response(401)).ask("s", {})
    assert exc.value.code == "typesafe_auth"
    with pytest.raises(AiReviewError) as exc:
        _client(lambda r: httpx.Response(422, text="bad question")).ask("s", {})
    assert exc.value.code == "typesafe_request" and not exc.value.retryable


# --------------------------------------------------------------------------- runner (database)


def seed_review(session) -> dict[str, int]:
    """One competitor product in needs_review with 7 candidates (one excluded, one rejected by a human)."""
    antalis = add_competitor(session, "antalis_fr", "Antalis France")
    pd = add_competitor(session, "packdiscount_fr", "Packdiscount")
    ids = {}
    product = add_product(
        session, pd, "PD1", "Caisse carton 300x200x150", "Caisse simple cannelure", {"length_mm": 300}
    )
    ids["product"] = product.id
    refs = [add_product(session, antalis, f"A{i}", f"Caisse {i}", "", {"length_mm": 300 + i}) for i in range(1, 8)]
    ids.update({f"A{i}": p.id for i, p in enumerate(refs, start=1)})
    match = ProductMatch(
        competitor_id=pd.id,
        product_id=product.id,
        status="needs_review",
        proposed_antalis_product_id=refs[0].id,
        score=Decimal("88"),
        revision=1,
        rejected_antalis_product_ids=[refs[2].id],
        decision_reasons=[{"code": "review_band", "message": "score 88 between 70 and 90"}],
    )
    session.add(match)
    session.flush()
    for i, ref in enumerate(refs, start=1):
        session.add(
            ProductMatchCandidate(
                match_id=match.id,
                antalis_product_id=ref.id,
                rank=None if i == 2 else i,
                excluded=i == 2,
                score=Decimal(90 - i),
                details={
                    "differences": [
                        {"kind": "dimension", "field": "length_mm", "competitor": 300, "reference": 300 + i}
                    ]
                },
            )
        )
    session.flush()
    ids["match"] = match.id
    return ids


class FakeJev:
    def __init__(self, reply):
        self.reply = reply
        self.requests: list[tuple] = []

    def ask(self, state, questions):
        self.requests.append((state, questions))
        return self.reply(state, questions) if callable(self.reply) else self.reply


@pytest.mark.db
def test_request_holds_product_data_and_five_usable_candidates(factory):
    with transaction(factory) as s:
        ids = seed_review(s)
        request = ai_review.build_request(s, s.get(ProductMatch, ids["match"]))
    refs = [c["reference"] for c in request.state["candidates"]]
    assert refs == ["A1", "A4", "A5", "A6", "A7"]  # A2 excluded, A3 rejected by a human, 5 at most
    assert request.options == {f"candidate_{i}": ids[r] for i, r in enumerate(refs, start=1)}
    product = request.state["competitor_product"]
    assert product["title"] == "Caisse carton 300x200x150" and product["description"] == "Caisse simple cannelure"
    assert request.state["candidates"][0]["matching_engine"]["differences"] == [
        {"kind": "dimension", "field": "length_mm", "competitor": 300, "reference": 301}
    ]
    assert set(request.questions["decision"]["criteria"]) == {*request.options, "none"}
    assert request.questions["any_match"]["type"] == "noul"


@pytest.mark.db
def test_runner_validates_as_bot_and_records_the_answer(factory):
    runtime = Runtime()
    with transaction(factory) as s:
        ids = seed_review(s)
    jev = FakeJev(answers("candidate_2", 0.97, 0.95))
    result = AiReviewRun(factory, s_competitor(factory, ids), runtime.config, jev.ask, model="jev-latest").run()
    assert result.status == "succeeded" and result.counters["validated"] == 1
    with transaction(factory) as s:
        match = s.get(ProductMatch, ids["match"])
        assert match.status == "validated" and match.antalis_product_id == ids["A4"]  # candidate_2 = A4
        assert match.decided_by == "bot:jev-latest" and "candidate_2" in match.decision_comment
        events = s.scalars(select(ProductMatchEvent.event).where(ProductMatchEvent.match_id == match.id)).all()
        assert events == ["validated", "ai_reviewed"]
        reviewed = s.scalar(select(ProductMatchEvent).where(ProductMatchEvent.event == "ai_reviewed"))
        assert reviewed.actor == "bot:jev-latest" and reviewed.data["outcome"] == "validated"
        assert reviewed.data["probability"] == 0.97

    # nothing left in the queue: a second run asks nothing
    jev2 = FakeJev(answers("none", 1.0, 0.0))
    assert AiReviewRun(factory, s_competitor(factory, ids), runtime.config, jev2.ask).run().counters["selected"] == 0
    assert jev2.requests == []


def s_competitor(factory, ids) -> int:
    with transaction(factory) as s:
        return s.get(ProductMatch, ids["match"]).competitor_id


@pytest.mark.db
def test_runner_rejects_leaves_undecided_and_dry_run(factory):
    runtime = Runtime()
    with transaction(factory) as s:
        ids = seed_review(s)
    competitor_id = s_competitor(factory, ids)

    AiReviewRun(factory, competitor_id, runtime.config, FakeJev(answers("none", 0.95, 0.5)).ask).run()
    with transaction(factory) as s:
        assert s.get(ProductMatch, ids["match"]).status == "needs_review"  # not certain: left for a human

    dry = AiReviewRun(factory, competitor_id, runtime.config, FakeJev(answers("none", 0.95, 0.02)).ask)
    assert dry.run(AiReviewOptions(dry_run=True)).counters["suggested_reject"] == 1
    with transaction(factory) as s:
        assert s.get(ProductMatch, ids["match"]).status == "needs_review"

    AiReviewRun(factory, competitor_id, runtime.config, FakeJev(answers("none", 0.95, 0.02)).ask).run()
    with transaction(factory) as s:
        match = s.get(ProductMatch, ids["match"])
        assert match.status == "rejected" and match.decided_by == "bot:jev-latest"
        outcomes = [
            e.data["outcome"]
            for e in s.scalars(
                select(ProductMatchEvent).where(ProductMatchEvent.event == "ai_reviewed").order_by(ProductMatchEvent.id)
            )
        ]
        assert outcomes == ["undecided", "suggested_reject", "rejected"]


@pytest.mark.db
def test_runner_skips_a_match_decided_meanwhile_and_counts_failures(factory):
    runtime = Runtime()
    with transaction(factory) as s:
        ids = seed_review(s)
    competitor_id = s_competitor(factory, ids)

    def human_decides_first(state, questions):
        with transaction(factory) as s:
            s.get(ProductMatch, ids["match"]).revision += 1
        return answers("candidate_1", 0.99, 0.99)

    result = AiReviewRun(factory, competitor_id, runtime.config, FakeJev(human_decides_first).ask).run()
    assert result.counters["skipped_changed"] == 1

    def down(state, questions):
        raise AiReviewError("typesafe_busy", "HTTP 529", retryable=True)

    failed = AiReviewRun(factory, competitor_id, runtime.config, FakeJev(down).ask).run()
    assert failed.status == "failed" and failed.counters["failed"] == 1


# --------------------------------------------------------------------------- job + API


@pytest.mark.db
def test_job_and_api(factory, tmp_path, monkeypatch):
    runtime = Runtime()
    with transaction(factory) as s:
        ids = seed_review(s)
    # the competitor's config file (the start route and the job look it up)
    pd_yaml = {**TOY_YAML, "key": "packdiscount_fr", "name": "Packdiscount"}
    (tmp_path / "packdiscount_fr.yaml").write_text(yaml.safe_dump(pd_yaml), encoding="utf-8")
    configs = load_competitor_configs(tmp_path)

    monkeypatch.delenv("TYPESAFE_API_KEY", raising=False)
    with transaction(factory) as s:
        pd = repo.get_competitor(s, "packdiscount_fr")
        assert jobs.allowed_tasks(s, pd, runtime.runtime)["ai_review"] == "ai_review_not_configured"
    monkeypatch.setenv("TYPESAFE_API_KEY", "k")
    with transaction(factory) as s:
        antalis = repo.get_competitor(s, "antalis_fr")
        assert jobs.allowed_tasks(s, antalis, runtime.runtime)["ai_review"] == "matching_reference"

    jev = FakeJev(answers("candidate_1", 0.99, 0.98))

    class Client:
        def __init__(self, key, model):
            self.model, self.requests, self.input_tokens, self.output_tokens = model, 0, 5, 1

        def ask(self, state, questions):
            self.requests += 1
            return jev.ask(state, questions)

        def close(self):
            pass

    monkeypatch.setattr(ai_review, "JevClient", Client)
    settings = Settings(
        database_url=None,
        scrapedo_api_key=None,
        competitor_config_dir=tmp_path,
        log_level="INFO",
        html_archive_dir=None,
    )
    app = create_app(
        settings, factory, api_key="k", auth_disabled=False, sync_competitors=False, matching=runtime.runtime
    )
    with TestClient(app, headers={"X-API-Key": "k"}) as client:
        estimate = client.post("/api/v1/competitors/packdiscount_fr/worker/estimate", json={"task": "ai_review"}).json()
        assert estimate["products"] == 1 and estimate["credits"] == 0
        response = client.post(
            "/api/v1/competitors/packdiscount_fr/worker/start",
            json={"task": "ai_review", "options": {"product_ids": [ids["product"]], "threshold": 0.95}},
        )
        assert response.status_code == 202, response.text
        job_id = response.json()["id"]
        jobs.claim_jobs(factory, "test", 1)
        status = jobs.run_job(factory, job_id, configs, lambda c: None, write_interval=0, matching=runtime.runtime)
        assert status == "succeeded"
        with transaction(factory) as s:
            job = s.get(WorkerJob, job_id)
            assert job.counters["validated"] == 1 and job.counters["jev_requests"] == 1
            assert job.progress["steps"][0]["name"] == "ai_review"
        assert len(jev.requests) == 1

        bot = client.get("/api/v1/matching/matches", params={"decided_by_bot": True}).json()["items"]
        assert [m["product"]["id"] for m in bot] == [ids["product"]] and bot[0]["decided_by_bot"] is True
        assert client.get("/api/v1/matching/matches", params={"decided_by_bot": False}).json()["total"] == 0
        history = client.get(f"/api/v1/matching/products/{ids['product']}").json()["history"]
        assert [e["event"] for e in history][:2] == ["ai_reviewed", "validated"]
        assert (
            client.post(
                "/api/v1/competitors/packdiscount_fr/worker/start",
                json={"task": "ai_review", "options": {"threshold": 0.3}},
            ).status_code
            == 422
        )

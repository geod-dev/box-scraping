"""API price refresh (Antalis customer prices): service, worker job and HTTP API, with a fake API."""

from __future__ import annotations

from decimal import Decimal
from pathlib import Path

import pytest
import yaml
from fastapi.testclient import TestClient
from sqlalchemy import select

from competitor_catalog.antalis_api import AntalisApiError, EnquiryLine, EnquiryResult, LinePrice
from competitor_catalog.api.main import create_app
from competitor_catalog.db import repositories as repo
from competitor_catalog.db.models import ApiPriceObservation, Product, WorkerJob
from competitor_catalog.db.session import transaction
from competitor_catalog.services import api_price_refresh as api_pricing
from competitor_catalog.services import jobs
from competitor_catalog.services.api_price_refresh import ApiPriceRefresh, ApiPriceRefreshOptions, ApiPricingConfig
from competitor_catalog.services.dispatcher import Dispatcher, DispatcherConfig
from competitor_catalog.services.runs import utcnow
from competitor_catalog.settings import Settings
from tests.conftest import FakeFetcher
from tests.test_jobs_db import TOY_YAML
from tests.toy_adapter import BASE, toy_site

pytestmark = pytest.mark.db

API_YAML = {**TOY_YAML, "options": {"api_pricing": {"enabled": True, "batch_size": 2}}}
PRICES = {"A1": Decimal("10.5"), "A2": Decimal("2.25"), "A3": Decimal("99")}


@pytest.fixture(autouse=True)
def credentials(monkeypatch):
    monkeypatch.setenv("ANTALIS_API_USER", "FR_1_test")
    monkeypatch.setenv("ANTALIS_API_PASSWORD", "pw")


@pytest.fixture
def config_dir(tmp_path: Path) -> Path:
    (tmp_path / "toy.yaml").write_text(yaml.safe_dump(API_YAML), encoding="utf-8")
    plain = {**TOY_YAML, "key": "plain", "name": "Plain competitor"}
    (tmp_path / "plain.yaml").write_text(yaml.safe_dump(plain), encoding="utf-8")
    return tmp_path


class FakeApi:
    """Prices the references of PRICES, like the real API (December 2026):

    * unit 'BAD' -> 0005, empty unit -> 0013, reference 'NA' -> 0016, unknown reference -> 0004;
    * one wrong line rejects the whole enquiry: header 0001, the other lines unpriced (0000, 0);
    * a line in unit 'PAK' rejects it without saying so: header 0001 and no line at all.
    """

    def __init__(self, fail_calls: set[int] | None = None):
        self.calls: list[list[EnquiryLine]] = []
        self.fail_calls = fail_calls or set()
        self.requests = 0

    def enquire(self, lines):
        self.calls.append(list(lines))
        self.requests += 1
        if len(self.calls) in self.fail_calls:
            raise AntalisApiError("timeout")
        if any(line.order_unit == "PAK" for line in lines):
            return EnquiryResult(currency=None, error_id="0001", lines=[])
        answers = []
        for nr, line in enumerate(lines, start=1):
            if line.order_unit == "BAD":
                error, price = "0005", None
            elif not line.order_unit:
                error, price = "0013", None
            elif line.product_id == "NA":
                error, price = "0016", None
            elif line.order_unit == "ZERO" or line.product_id == "Z0":  # what the real API does: 0, no error
                error, price = "0000", Decimal(0)
            elif line.product_id in PRICES:
                error, price = "0000", PRICES[line.product_id]
            else:
                error, price = "0004", None
            answers.append(
                LinePrice(
                    line_nr=nr,
                    product_id=line.product_id,
                    order_unit=line.order_unit,
                    quantity=line.quantity,
                    unit_price=price,
                    price_qty=Decimal(1) if price else None,
                    price_unit="ST" if price else None,
                    material_price=price,
                    vat=None,
                    total_price=None,
                    discount=Decimal(5) if price else None,
                    available="Y",
                    price_valid_till=None,
                    error_id=error,
                )
            )
        if any(a.error_id != "0000" for a in answers):
            for a in answers:
                if a.error_id == "0000":
                    a.unit_price = a.price_qty = a.price_unit = a.material_price = a.discount = a.available = None
            return EnquiryResult(currency=None, error_id="0001", lines=answers)
        return EnquiryResult(currency="EUR", error_id="0000", lines=answers)

    def close(self):
        pass


def setup_products(factory, config_dir, units: dict[str, str]) -> int:
    from competitor_catalog.core.config import load_competitor_configs

    configs = load_competitor_configs(config_dir)
    with transaction(factory) as s:
        for config in configs.values():
            repo.upsert_competitor(s, config)
        competitor = repo.get_competitor(s, "toy")
        competitor.last_full_catalog_at = utcnow()
        for ref, unit in units.items():
            s.add(
                Product(
                    competitor_id=competitor.id,
                    identity_key=f"ref:{ref}",
                    catalog_reference=ref,
                    url=f"{BASE}/p/{ref}",
                    title=f"Product {ref}",
                    extra={"price_unit": {"unitCode": unit, "minOrderQty": 2.0}} if unit else {},
                )
            )
        return competitor.id


def observations(factory) -> dict[str, list[ApiPriceObservation]]:
    with transaction(factory) as s:
        rows = s.execute(
            select(Product.catalog_reference, ApiPriceObservation)
            .join(Product, Product.id == ApiPriceObservation.product_id)
            .order_by(ApiPriceObservation.id)
        ).all()
        s.expunge_all()
    result: dict[str, list[ApiPriceObservation]] = {}
    for ref, obs in rows:
        result.setdefault(ref, []).append(obs)
    return result


def run(factory, competitor_id, api, options=None):
    return ApiPriceRefresh(factory, competitor_id, api.enquire, ApiPricingConfig(enabled=True, batch_size=2)).run(
        options or ApiPriceRefreshOptions()
    )


def test_prices_in_batches_and_stores_refusals(factory, config_dir):
    competitor_id = setup_products(factory, config_dir, {"A1": "ZBX", "A2": "", "A3": "BAD", "ZZ": "ST"})
    api = FakeApi()
    result = run(factory, competitor_id, api)
    assert result.status == "succeeded"
    # 4 products in batches of 2, plus one retry of A3 with the fallback unit (unknown order unit)
    assert [[line.product_id for line in call] for call in api.calls] == [["A1", "A2"], ["A3", "ZZ"], ["A3"]]
    assert api.calls[0][0] == EnquiryLine("A1", "ZBX", Decimal(2))  # unit + minimum order quantity of the page
    assert api.calls[0][1] == EnquiryLine("A2", "ZBX", Decimal(1))  # no unit on the page: the fallback unit
    assert api.calls[2][0] == EnquiryLine("A3", "ZBX", Decimal(1))
    obs = observations(factory)
    assert obs["A1"][0].unit_price == Decimal("10.5") and obs["A1"][0].currency == "EUR"
    assert obs["A1"][0].discount_percent == Decimal(5) and obs["A1"][0].error_code is None
    assert obs["A3"][0].unit_price == Decimal(99) and obs["A3"][0].requested_unit == "ZBX"
    assert obs["ZZ"][0].unit_price is None and obs["ZZ"][0].error_code == "0004"
    assert obs["ZZ"][0].error_message == "unknown product"
    assert result.counters["priced"] == 3 and result.counters["api_errors"] == 1
    assert result.counters["api_error_codes"] == {"0004": 1} and result.counters["unit_retries"] == 1


def test_enquiry_rejected_for_some_lines_is_asked_again_without_them(factory, config_dir):
    competitor_id = setup_products(factory, config_dir, {"A1": "ST", "NA": "ST"})
    api = FakeApi()
    result = run(factory, competitor_id, api)
    # NA (not available) rejects the enquiry: A1 comes back unpriced, and is asked again alone
    assert [[line.product_id for line in call] for call in api.calls] == [["A1", "NA"], ["A1"]]
    obs = observations(factory)
    assert obs["A1"][0].unit_price == Decimal("10.5") and obs["A1"][0].currency == "EUR"
    assert "first_attempt" not in obs["A1"][0].details  # not a unit retry
    assert obs["NA"][0].error_code == "0016" and obs["NA"][0].unit_price is None
    assert result.status == "succeeded" and result.counters["enquiries_rejected"] == 1
    assert result.counters["priced"] == 1 and result.counters["api_error_codes"] == {"0016": 1}
    assert "unit_retries" not in result.counters


def test_enquiry_rejected_without_naming_its_wrong_line_is_halved(factory, config_dir):
    competitor_id = setup_products(factory, config_dir, {"A1": "ST", "A2": "PAK"})
    api = FakeApi()
    result = run(factory, competitor_id, api)
    # rejected without any line: asked in halves; A2 rejected alone is asked again in the fallback unit
    assert [[(line.product_id, line.order_unit) for line in call] for call in api.calls] == [
        [("A1", "ST"), ("A2", "PAK")],
        [("A1", "ST")],
        [("A2", "PAK")],
        [("A2", "ZBX")],
    ]
    obs = observations(factory)
    assert obs["A1"][0].unit_price == Decimal("10.5")
    assert obs["A2"][0].unit_price == Decimal("2.25") and obs["A2"][0].requested_unit == "ZBX"
    assert obs["A2"][0].details["first_attempt"]["error_code"] == "0001"
    assert result.status == "succeeded" and result.counters["priced"] == 2
    assert result.counters["enquiries_rejected"] == 1 and result.counters["unit_retries"] == 1


def test_zero_price_is_no_price_and_is_asked_again_with_the_fallback_unit(factory, config_dir):
    competitor_id = setup_products(factory, config_dir, {"A1": "ZERO", "Z0": "ST"})
    api = FakeApi()
    result = run(factory, competitor_id, api)
    # both answered 0 without error code: asked again with the fallback unit and quantity 1
    assert api.calls[1] == [EnquiryLine("A1", "ZBX", Decimal(1)), EnquiryLine("Z0", "ZBX", Decimal(1))]
    obs = observations(factory)
    assert obs["A1"][0].unit_price == Decimal("10.5") and obs["A1"][0].error_code is None
    assert obs["A1"][0].details["first_attempt"]["error_code"] == "no_price"
    zero = obs["Z0"][0]
    assert zero.unit_price is None and zero.error_code == "no_price"
    assert zero.error_message == "no price returned (unit price 0)"
    assert zero.details["raw_line"] == {}  # fake answers carry no raw XML
    assert result.counters["priced"] == 1 and result.counters["api_error_codes"] == {"no_price": 1}


def test_failed_enquiry_makes_a_partial_run_and_selection_options(factory, config_dir):
    competitor_id = setup_products(factory, config_dir, {"A1": "ST", "A2": "ST", "A3": "ST"})
    result = run(factory, competitor_id, FakeApi(fail_calls={1}))
    assert result.status == "partial" and result.counters["products_failed"] == 2
    assert set(observations(factory)) == {"A3"}

    # skip_fresh_hours: A3 was priced just now
    api = FakeApi()
    run(factory, competitor_id, api, ApiPriceRefreshOptions(skip_fresh_hours=1))
    assert [line.product_id for call in api.calls for line in call] == ["A1", "A2"]

    api = FakeApi()
    run(factory, competitor_id, api, ApiPriceRefreshOptions(references=["A2"]))
    assert [line.product_id for call in api.calls for line in call] == ["A2"]

    all_failed = run(factory, competitor_id, FakeApi(fail_calls={1, 2}))
    assert all_failed.status == "failed"


def test_include_failed_false_leaves_out_products_whose_last_answer_failed(factory, config_dir):
    competitor_id = setup_products(factory, config_dir, {"A1": "ST", "ZZ": "ST", "A2": "ST"})
    run(factory, competitor_id, FakeApi(), ApiPriceRefreshOptions(references=["A1", "ZZ"]))
    assert observations(factory)["ZZ"][0].error_code == "0004"  # unknown product

    # default: everything is asked again
    api = FakeApi()
    run(factory, competitor_id, api)
    assert sorted(line.product_id for call in api.calls for line in call) == ["A1", "A2", "ZZ"]

    # without the failed ones: A1 (priced) and A2 (never asked) only, in one enquiry
    api = FakeApi()
    options = ApiPriceRefreshOptions(include_failed=False)
    result = run(factory, competitor_id, api, options)
    assert [[line.product_id for line in call] for call in api.calls] == [["A1", "A2"]]
    assert result.status == "succeeded" and result.counters["products_selected"] == 2
    with transaction(factory) as s:
        assert api_pricing.count_selection(s, competitor_id, {"include_failed": False}) == 2


def test_task_availability(factory, config_dir, monkeypatch):
    setup_products(factory, config_dir, {"A1": "ST"})
    with transaction(factory) as s:
        toy = repo.get_competitor(s, "toy")
        plain = repo.get_competitor(s, "plain")
        assert jobs.allowed_tasks(s, toy)["api_price_refresh"] is None
        assert "api_price_refresh" not in jobs.allowed_tasks(s, plain)
        with pytest.raises(jobs.JobRequestError) as exc:
            jobs.enqueue_job(s, plain, None, "api_price_refresh")
        assert exc.value.code == "api_pricing_unsupported"
    monkeypatch.delenv("ANTALIS_API_PASSWORD")
    with transaction(factory) as s:
        assert jobs.allowed_tasks(s, repo.get_competitor(s, "toy"))["api_price_refresh"] == "api_pricing_not_configured"


def test_worker_job_and_http_api(factory, config_dir, monkeypatch):
    setup_products(factory, config_dir, {"A1": "ST", "A2": "ST", "ZZ": "ST"})
    api = FakeApi()
    monkeypatch.setattr(api_pricing, "make_client", lambda config: api)
    dispatcher = Dispatcher(
        factory,
        config_dir,
        lambda config: FakeFetcher(toy_site()),
        DispatcherConfig(poll_seconds=0),
        write_interval=0,
    )
    dispatcher.startup()

    settings = Settings(
        database_url=None,
        scrapedo_api_key=None,
        competitor_config_dir=config_dir,
        log_level="INFO",
        html_archive_dir=None,
    )
    app = create_app(settings, factory, api_key="k", auth_disabled=False)
    with TestClient(app, headers={"X-API-Key": "k"}) as client:
        detail = client.get("/api/v1/competitors/toy").json()
        assert detail["worker"]["tasks"]["api_price_refresh"] == {"allowed": True, "reason": None}
        assert detail["estimates"]["api_price_refresh"]["requests"] == 2  # 3 products, batches of 2
        assert detail["estimates"]["api_price_refresh"]["credits"] == 0
        assert "api_price_refresh" not in client.get("/api/v1/competitors/plain").json()["estimates"]

        response = client.post("/api/v1/competitors/toy/worker/start", json={"task": "api_price_refresh"})
        assert response.status_code == 202, response.text
        job_id = response.json()["id"]
        dispatcher.tick()
        for thread in list(dispatcher.threads.values()):
            thread.join(30)

        with transaction(factory) as s:
            job = s.get(WorkerJob, job_id)
            assert job.status == "succeeded", job.error
            assert job.counters["priced"] == 2 and job.progress["percent"] == 100.0

        job_out = client.get(f"/api/v1/jobs/{job_id}").json()
        assert job_out["task"] == "api_price_refresh"
        assert job_out["progress"]["steps"][0]["name"] == "fetch_api_prices"

        products = client.get("/api/v1/products", params={"competitor": "toy", "sort": "title"}).json()["items"]
        by_ref = {p["catalog_reference"]: p for p in products}
        assert by_ref["A1"]["api_price"]["unit_price"] == "10.5"
        assert by_ref["ZZ"]["api_price"]["error_code"] == "0004"

        product_id = by_ref["A2"]["id"]
        assert client.get(f"/api/v1/products/{product_id}").json()["api_price"]["unit_price"] == "2.25"
        history = client.get(f"/api/v1/products/{product_id}/api-prices").json()
        assert len(history) == 1 and history[0]["job_id"] == job_id

        assert (
            client.post("/api/v1/competitors/plain/worker/start", json={"task": "api_price_refresh"}).json()["error"][
                "code"
            ]
            == "api_pricing_unsupported"
        )

        # filter / sort / counts by latest API answer (A1 10.5, A2 2.25, ZZ refused)
        def refs(**params):
            items = client.get("/api/v1/products", params={"competitor": "toy", **params}).json()["items"]
            return [p["catalog_reference"] for p in items]

        assert sorted(refs(api_price="priced")) == ["A1", "A2"]
        assert refs(api_price="not_priced") == ["ZZ"]
        assert refs(api_price="never") == []
        assert refs(sort="api_price", order="desc") == ["A1", "A2", "ZZ"]  # unpriced last
        assert refs(sort="api_price", order="asc") == ["A2", "A1", "ZZ"]
        facets = client.get("/api/v1/products/facets", params={"competitor": "toy"}).json()
        assert {f["value"]: f["count"] for f in facets["api_prices"]} == {"priced": 2, "not_priced": 1, "never": 0}
        assert client.get("/api/v1/products", params={"api_price": "bogus"}).status_code == 422

        # a later answer wins: A1 now answered 0 -> not priced
        with transaction(factory) as s:
            a1 = s.scalar(select(Product).where(Product.catalog_reference == "A1"))
            s.add(
                ApiPriceObservation(
                    product_id=a1.id, observed_at=utcnow(), source="test", error_code="no_price", unit_price=None
                )
            )
        assert refs(api_price="priced") == ["A2"]
        assert sorted(refs(api_price="not_priced")) == ["A1", "ZZ"]

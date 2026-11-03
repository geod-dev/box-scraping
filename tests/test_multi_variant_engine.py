"""Engine support for pages that hold several products (a variants table: one URL, one row per product).

The toy adapter below serves a product page listing three variants under one URL. Each variant is
a product of its own (distinct catalog reference), but the page is one request.
"""

from __future__ import annotations

import json
from dataclasses import replace
from decimal import Decimal
from typing import Any

import pytest
from sqlalchemy import func, select

from competitor_catalog.core.adapter import load_adapter
from competitor_catalog.core.config import parse_competitor_config
from competitor_catalog.core.types import CategoryRef, PriceSnapshot, ProductData, ProductPricePage
from competitor_catalog.db import repositories as repo
from competitor_catalog.db.models import Product, ScrapeObservation, ScrapeRun, ScrapeRunItem
from competitor_catalog.db.session import transaction
from competitor_catalog.http.base import FetchedPage
from competitor_catalog.services.catalog_sync import CatalogSync, CatalogSyncOptions
from competitor_catalog.services.estimates import estimate_job
from competitor_catalog.services.price_refresh import PriceRefresh, PriceRefreshOptions
from competitor_catalog.services.runs import RunObserver
from tests.conftest import FakeFetcher
from tests.toy_adapter import ToyAdapter

pytestmark = pytest.mark.db

BASE = "https://variants.test"
ROOT, CAT, FAMILY = f"{BASE}/root", f"{BASE}/cat", f"{BASE}/family/pr"
VARIANTS: list[dict[str, Any]] = [
    {"ref": "V1", "tiers": [{"price": 10, "min": 1}]},
    {"ref": "V2", "tiers": [{"price": 20, "min": 1}]},
    {"ref": "V3", "tiers": [{"price": 30, "min": 1}]},
]
CONFIG = parse_competitor_config(
    {
        "key": "variants",
        "name": "Variants competitor",
        "base_url": BASE,
        "adapter": "tests.test_multi_variant_engine:VariantAdapter",
        "root_urls": [ROOT],
        "request_interval_seconds": 0,
    }
)


class VariantAdapter(ToyAdapter):
    """Toy adapter whose product page holds one product per variant row (``variants``)."""

    def _snapshot(self, variant: dict[str, Any]) -> PriceSnapshot:
        snapshot = self._prices(variant)
        currency = variant.get("currency")  # tests only: an invalid currency makes one variant fail to store
        if currency:
            snapshot.tiers = [replace(tier, currency=currency) for tier in snapshot.tiers]
        return snapshot

    def parse_products(self, page: FetchedPage) -> list[ProductData]:
        data = self._load(page)
        return [
            ProductData(
                url=data["url"],
                catalog_reference=variant["ref"],
                external_id=variant["ref"],
                title=f"Variant {variant['ref']}",
                category=CategoryRef(url=data["category_url"], external_id=data["category_id"]),
                prices=self._snapshot(variant),
            )
            for variant in data["variants"]
        ]

    def parse_price_pages(self, page: FetchedPage) -> list[ProductPricePage]:
        data = self._load(page)
        return [
            ProductPricePage(url=data["url"], catalog_reference=variant["ref"], prices=self._snapshot(variant))
            for variant in data["variants"]
        ]


def variant_site(variants: list[dict[str, Any]] = VARIANTS) -> dict[str, str]:
    """root -> one category listing the family page -> the family page with its variants."""
    pages: dict[str, Any] = {
        ROOT: {"type": "listing", "category": {"url": ROOT, "name": "Root", "kind": "root"}, "children": [CAT]},
        CAT: {
            "type": "listing",
            "category": {"url": CAT, "name": "Cat", "id": "CC", "ancestors": [ROOT]},
            "products": [{"url": FAMILY}],
        },
        FAMILY: {
            "type": "product",
            "url": FAMILY,
            "category_url": CAT,
            "category_id": "CC",
            "variants": variants,
        },
    }
    return {url: json.dumps(page) for url, page in pages.items()}


class Env:
    def __init__(self, factory):
        self.factory = factory
        self.adapter = load_adapter(CONFIG)
        with transaction(factory) as session:
            self.competitor_id = repo.upsert_competitor(session, CONFIG).id

    def sync(self, site, failing=None, **options):
        fetcher = FakeFetcher(site, failing=failing)
        result = CatalogSync(self.adapter, fetcher, self.factory, self.competitor_id, RunObserver()).run(
            CatalogSyncOptions(**options)
        )
        return result, fetcher

    def refresh(self, site, failing=None, **options):
        fetcher = FakeFetcher(site, failing=failing)
        result = PriceRefresh(self.adapter, fetcher, self.factory, self.competitor_id, RunObserver()).run(
            PriceRefreshOptions(**options)
        )
        return result, fetcher

    def products(self) -> dict[str, Product]:
        with transaction(self.factory) as s:
            return {
                p.catalog_reference: p
                for p in s.scalars(select(Product).where(Product.competitor_id == self.competitor_id))
            }

    def prices(self, reference: str) -> list[Decimal]:
        with transaction(self.factory) as s:
            pid = s.scalar(select(Product.id).where(Product.catalog_reference == reference))
            return [
                o.price
                for o in s.scalars(
                    select(ScrapeObservation).where(ScrapeObservation.product_id == pid).order_by(ScrapeObservation.id)
                )
            ]

    def items(self, run_id: int) -> list[ScrapeRunItem]:
        with transaction(self.factory) as s:
            return list(s.scalars(select(ScrapeRunItem).where(ScrapeRunItem.scrape_run_id == run_id)))

    def count_missing(self) -> int:
        with transaction(self.factory) as s:
            return s.scalar(select(func.count()).select_from(Product).where(Product.status == "missing"))


@pytest.fixture
def env(factory) -> Env:
    return Env(factory)


# --------------------------------------------------------------------------- catalog sync


def test_sync_stores_every_variant_of_one_page(env):
    result, fetcher = env.sync(variant_site(), root_urls=[FAMILY])
    assert result.status == "succeeded", result.incomplete_reasons
    assert fetcher.requests == [FAMILY]
    assert result.counters["pages_fetched"] == 1
    assert result.counters["products_seen"] == 3 and result.counters["products_created"] == 3

    products = env.products()
    assert set(products) == {"V1", "V2", "V3"}
    assert {p.url for p in products.values()} == {FAMILY}
    assert {p.category_id for p in products.values()} == {products["V1"].category_id}

    items = [i for i in env.items(result.run_id) if i.item_type == "product"]
    assert len(items) == 3
    assert all(i.status == "succeeded" and i.url == FAMILY for i in items)
    assert sorted(i.product_id for i in items) == sorted(p.id for p in products.values())
    assert env.prices("V2") == [Decimal("20")]
    assert result.counters["observations_created"] == 3


def test_variant_failing_to_store_does_not_lose_its_siblings(env):
    site = variant_site([*VARIANTS[:1], {**VARIANTS[1], "currency": "EURO"}, VARIANTS[2]])  # not ISO 4217: rejected
    result, _ = env.sync(site, root_urls=[FAMILY])
    assert result.status == "partial"
    assert set(env.products()) == {"V1", "V3"}
    assert result.counters["products_seen"] == 2 and result.counters["products_failed"] == 1
    failed = [i for i in env.items(result.run_id) if i.status == "failed"]
    assert len(failed) == 1 and failed[0].url == FAMILY


def test_resume_keeps_every_variant_of_the_page(env):
    site = variant_site()
    first, _ = env.sync(site)
    assert first.status == "succeeded"
    result, fetcher = env.sync(site, resume_within_hours=48)
    assert result.status == "succeeded", result.incomplete_reasons
    assert FAMILY not in fetcher.requests  # synced recently: the page is not fetched again
    assert result.counters["products_seen"] == 3
    with transaction(env.factory) as s:
        run = s.get(ScrapeRun, result.run_id)
        assert run.stats["products_resumed"] == 3
        assert {p.catalog_reference: p.last_seen_run_id for p in s.scalars(select(Product))} == {
            "V1": result.run_id,
            "V2": result.run_id,
            "V3": result.run_id,
        }
    assert env.count_missing() == 0


def test_resume_still_skips_a_single_product_page_reached_by_its_url(env):
    site = variant_site(VARIANTS[:1])
    first, _ = env.sync(site)
    assert first.status == "succeeded"
    result, fetcher = env.sync(site, resume_within_hours=48)
    assert result.status == "succeeded"
    assert FAMILY not in fetcher.requests  # one product, synced recently: not fetched again
    assert result.counters["products_seen"] == 1
    with transaction(env.factory) as s:
        assert s.get(ScrapeRun, result.run_id).stats["products_resumed"] == 1


class SimulatedCrash(BaseException):
    """A process killed between two variant transactions. Not an Exception: nothing in the engine catches it."""


def test_resume_after_a_crash_after_the_first_variant_stores_the_others(env, monkeypatch):
    site = variant_site()
    original = CatalogSync._store_product

    def store(self, tracker, link, data, page, *, single):
        if data.catalog_reference == "V2":
            raise SimulatedCrash(data.catalog_reference)
        return original(self, tracker, link, data, page, single=single)

    monkeypatch.setattr(CatalogSync, "_store_product", store)
    with pytest.raises(SimulatedCrash):
        env.sync(site, root_urls=[FAMILY])
    monkeypatch.undo()
    assert set(env.products()) == {"V1"}  # one stored variant: the page is partly stored

    result, fetcher = env.sync(site, resume_within_hours=48)
    assert result.status == "succeeded", result.incomplete_reasons
    assert FAMILY in fetcher.requests  # fetched again, not confirmed from its one stored variant
    assert set(env.products()) == {"V1", "V2", "V3"}
    assert env.count_missing() == 0


# --------------------------------------------------------------------------- price refresh


def test_price_refresh_fetches_the_shared_page_once(env):
    env.sync(variant_site())
    changed = [{**v, "tiers": [{"price": 10 + i, "min": 1}]} for i, v in enumerate(VARIANTS, start=1)]
    result, fetcher = env.refresh(variant_site(changed), references=["V1", "V2"])
    assert result.status == "succeeded"
    assert fetcher.requests == [FAMILY]
    assert result.counters["pages_fetched"] == 1 and result.counters["products_seen"] == 2
    assert env.prices("V1") == [Decimal("10"), Decimal("11")]
    assert env.prices("V2") == [Decimal("20"), Decimal("12")]
    assert env.prices("V3") == [Decimal("30")]  # not selected: untouched
    assert len(env.products()) == 3


def test_variant_gone_from_the_page_fails_only_its_product(env):
    env.sync(variant_site())
    result, _ = env.refresh(variant_site(VARIANTS[:2]), references=["V1", "V2", "V3"])
    assert result.status == "partial"
    assert result.counters["products_seen"] == 2 and result.counters["products_failed"] == 1
    failed = [i for i in env.items(result.run_id) if i.status == "failed"]
    assert len(failed) == 1
    assert failed[0].product_id == env.products()["V3"].id
    assert "identity mismatch" in failed[0].error_message
    assert env.prices("V3") == [Decimal("30")]


def test_page_fetch_failure_fails_every_product_of_the_page_once(env):
    env.sync(variant_site())
    result, fetcher = env.refresh(variant_site(), failing={FAMILY}, references=["V1", "V2", "V3"])
    assert result.status == "partial"
    assert fetcher.requests == [FAMILY]
    assert result.counters["pages_failed"] == 1 and result.counters["products_failed"] == 3
    assert sorted(i.product_id for i in env.items(result.run_id) if i.status == "failed") == sorted(
        p.id for p in env.products().values()
    )


# --------------------------------------------------------------------------- estimates


def test_estimates_count_pages_not_variants(env):
    env.sync(variant_site())
    with transaction(env.factory) as s:
        refresh = estimate_job(s, env.competitor_id, CONFIG, "price_refresh", {})
        catalog = estimate_job(s, env.competitor_id, CONFIG, "catalog_sync", {})
    assert refresh.products == 1 and refresh.requests == 1
    assert catalog.products == 1

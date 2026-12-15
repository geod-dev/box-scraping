"""Shop tasks (export, stock) against the database and an in-memory shop (tests/shop_fakes.py)."""

from __future__ import annotations

from decimal import Decimal
from pathlib import Path

import pytest
import yaml
from sqlalchemy import select, text

from competitor_catalog.core.config import load_competitor_configs
from competitor_catalog.db import repositories as repo
from competitor_catalog.db.models import ApiPriceObservation, Category, Product, ShopListing
from competitor_catalog.db.session import transaction
from competitor_catalog.services import jobs, shop_tasks
from competitor_catalog.services.runs import utcnow
from competitor_catalog.services.shop_export import ShopExport, ShopExportOptions
from competitor_catalog.shop.config import ShopConfig
from competitor_catalog.shop.model import ListingRef, Price
from tests.shop_fakes import FakeListing, FakeShop
from tests.test_jobs_db import TOY_YAML, Env
from tests.toy_adapter import BASE

pytestmark = pytest.mark.db

SHOP_YAML = {**TOY_YAML, "options": {"shop_export": {"enabled": True, "category_skip_levels": 1}}}
CONFIG = ShopConfig(enabled=True, category_skip_levels=1)


@pytest.fixture
def config_dir(tmp_path: Path) -> Path:
    (tmp_path / "toy.yaml").write_text(yaml.safe_dump(SHOP_YAML), encoding="utf-8")
    plain = {**TOY_YAML, "key": "plain", "name": "Plain competitor"}
    (tmp_path / "plain.yaml").write_text(yaml.safe_dump(plain), encoding="utf-8")
    return tmp_path


@pytest.fixture(autouse=True)
def shop_credentials(monkeypatch):
    monkeypatch.setenv("SHOPIFY_STORE", "toy-store")
    monkeypatch.setenv("SHOPIFY_ACCESS_TOKEN", "shpat_test")
    monkeypatch.delenv("SHOPIFY_CLIENT_ID", raising=False)
    monkeypatch.delenv("SHOPIFY_CLIENT_SECRET", raising=False)


def product(competitor_id: int, category_id: int | None, ref: str, **extra_fields) -> Product:
    return Product(
        competitor_id=competitor_id,
        category_id=category_id,
        identity_key=f"ref:{ref}",
        catalog_reference=ref,
        url=f"{BASE}/p/{ref}",
        title=f"Caisse {ref}",
        description=f"Caisse {ref}, paquet de 10",
        long_description="Texte long.",
        images=[{"url": f"{BASE}/img/{ref}.jpg", "position": 0}],
        attributes=[{"label": "Couleur", "value": "Brun", "source": "characteristics"}],
        extra={
            "price_unit": {"desc": "unité", "minOrderQty": 10, "step": 10},
            "documents": [{"url": f"{BASE}/pdf/{ref}.pdf", "title": f"Fiche {ref}"}],
        },
        **extra_fields,
    )


API_COSTS = {"A1": Decimal("6.48"), "A2": Decimal("5"), "OLD": Decimal("5")}  # per 10 units


def setup(factory, config_dir, api_priced=("A1", "A2", "OLD")) -> int:
    """The toy catalog: A1, A2, OLD (missing) and WEB (a web price only, never priced by the API). Only
    the ``api_priced`` references have an Antalis customer price: the others are not for the shop."""
    configs = load_competitor_configs(config_dir)
    with transaction(factory) as s:
        for config in configs.values():
            repo.upsert_competitor(s, config)
        competitor = repo.get_competitor(s, "toy")
        competitor.last_full_catalog_at = utcnow()
        top = Category(competitor_id=competitor.id, name="Packaging", url=f"{BASE}/c/top")
        s.add(top)
        s.flush()
        leaf = Category(competitor_id=competitor.id, parent_id=top.id, name="Caisses", url=f"{BASE}/c/caisses")
        s.add(leaf)
        s.flush()
        s.add(product(competitor.id, leaf.id, "A1"))
        s.add(product(competitor.id, leaf.id, "A2"))
        s.add(product(competitor.id, None, "OLD", status="missing"))
        s.add(product(competitor.id, leaf.id, "WEB"))
        s.flush()
        for ref in api_priced:
            s.add(
                ApiPriceObservation(
                    product_id=s.scalar(select(Product.id).where(Product.catalog_reference == ref)),
                    observed_at=utcnow(),
                    source="antalis_stock_price",
                    requested_quantity=Decimal(10),
                    line_amount=API_COSTS[ref],
                )
            )
        s.flush()
        a1 = s.scalar(select(Product).where(Product.catalog_reference == "A1"))
        s.execute(  # the scraped price of A1 (A2 was never priced)
            text(
                "INSERT INTO scrape_observations (product_id, capture_id, observed_at, price, currency, price_basis,"
                " price_unit_quantity, tax_mode, min_quantity) VALUES (:p, gen_random_uuid(), now(), 0.81, 'EUR',"
                " 'unit', 1, 'excl_tax', 10)"
            ),
            {"p": a1.id},
        )
        return competitor.id


def run(factory, competitor_id, shop, **options):
    return ShopExport(factory, competitor_id, shop, CONFIG).run(ShopExportOptions(**options))


def stored(factory, reference: str) -> ShopListing | None:
    with transaction(factory) as s:
        row = s.scalar(
            select(ShopListing)
            .join(Product, Product.id == ShopListing.product_id)
            .where(Product.catalog_reference == reference)
        )
        if row is not None:
            s.expunge(row)
        return row


def test_export_creates_then_updates_without_duplicates(factory, config_dir):
    competitor_id = setup(factory, config_dir)
    shop = FakeShop()
    result = run(factory, competitor_id, shop, references=["A1", "A2", "NOPE"])

    assert result.status == "partial" and "NOPE" in result.error  # NOPE is not in the scraped catalog
    assert result.counters["products_created"] == 2 and result.counters["not_found_references"] == ["NOPE"]
    a1 = shop.listing("A1")
    assert a1.title == "Caisse A1" and a1.status == "draft"
    assert a1.price == Price(Decimal("0.8100"), Decimal("0.9720"))  # the catalog price as a placeholder
    assert shop.listing("A2").price == Price(0, 0) and result.counters["products_without_price"] == 1
    assert list(shop.collections) == ["caisses"] and a1.collection_ids == (shop.collections["caisses"],)
    assert result.counters["collections_created"] == 1
    assert "Documentation" in a1.description_html and "https://cdn.shop/" in a1.description_html
    row = stored(factory, "A1")
    assert (row.shop_product_id, row.shop_variant_id) == (a1.ref.product_id, a1.ref.variant_id)
    assert row.image_urls == [f"{BASE}/img/A1.jpg"] and row.stock_tracked is False
    assert row.documents[f"{BASE}/pdf/A1.pdf"]["url"].startswith("https://cdn.shop/")

    # the shop owns the price and the status once the product exists
    a1.price = Price(Decimal("1.5"), Decimal("1.8"))
    with transaction(factory) as s:
        p = s.scalar(select(Product).where(Product.catalog_reference == "A1"))
        p.title = "Caisse A1 renommée"
        p.images = [{"url": f"{BASE}/img/A1-new.jpg", "position": 0}]
    files = len(shop.files)
    again = run(factory, competitor_id, shop, references=["A1"])
    assert again.status == "succeeded" and again.counters["products_updated"] == 1
    assert len(shop.listings) == 2 and len(shop.files) == files  # no duplicate, the sheet is reused
    assert a1.title == "Caisse A1 renommée" and a1.price.net == Decimal("1.5") and a1.status == "draft"
    assert a1.images == (f"{BASE}/img/A1-new.jpg",) and a1.writes[-1].images is True
    run(factory, competitor_id, shop, references=["A1"])
    assert a1.writes[-1].images is False  # same images: not sent again

    published = run(factory, competitor_id, shop, references=["A1", "A2"], activate=True, update_prices=True)
    assert a1.status == "active" and a1.price.net == Decimal("0.8100")
    assert shop.listing("A2").status == "draft"  # never published without a price
    assert published.counters["products_kept_unpublished_without_price"] == 1


def test_products_without_api_price_are_not_exported(factory, config_dir):
    competitor_id = setup(factory, config_dir)
    shop = FakeShop()
    result = run(factory, competitor_id, shop, references=["A1", "WEB"])  # WEB: web price only
    assert set(shop.listings) == {"A1"}
    assert result.counters["not_found_references"] == ["WEB"] and result.status == "partial"
    whole = FakeShop()
    run(factory, competitor_id, whole)  # the whole catalog: the active products with an API price
    assert set(whole.listings) == {"A1", "A2"}


def test_adoption_failures_and_documents_being_processed(factory, config_dir):
    competitor_id = setup(factory, config_dir)
    shop = FakeShop(failing_skus=("A1",), processing=(f"{BASE}/pdf/A2.pdf",))
    in_shop = ListingRef("gid://shopify/Product/77", "gid://shopify/ProductVariant/77", "gid://inv/77")
    shop.listings["A2"] = FakeListing(in_shop, "A2", price=Price(Decimal(5), Decimal(6)), status="active")

    result = run(factory, competitor_id, shop)  # every active product: A1 and A2, not the missing OLD
    assert result.status == "partial" and result.counters["products_failed"] == 1
    assert result.counters["failures"][0]["reference"] == "A1"
    assert result.counters["products_adopted"] == 1 and result.counters["products_updated"] == 1
    a2 = shop.listing("A2")
    assert a2.status == "active" and a2.price.net == Decimal(5)  # adopted: the shop keeps its status and price
    assert "Documentation" not in a2.description_html  # the sheet is still processed: no dead link
    assert stored(factory, "A2").documents[f"{BASE}/pdf/A2.pdf"]["url"] is None

    shop.processing.clear()
    run(factory, competitor_id, shop, references=["A2"])
    assert "Documentation" in a2.description_html  # linked later...
    assert [url for url in shop.files.values() if "A2" in url] == [f"{BASE}/pdf/A2.pdf"]  # ... hosted once

    # another shop, where A2 was never listed (deleted there), and that cannot host documents
    down = FakeShop(documents_down=True)
    result = run(factory, competitor_id, down, include_missing=True)
    assert result.status == "succeeded" and set(down.listings) == {"A1", "A2", "OLD"}
    assert result.counters["products_relisted"] == 1 and result.counters["products_created"] == 3
    assert result.counters["documents_failed"] == 2  # A1 and OLD: the sheet of A2 was hosted before
    assert stored(factory, "A2").shop_variant_id == down.listing("A2").ref.variant_id


def test_task_availability_and_job(factory, config_dir, monkeypatch):
    setup(factory, config_dir)
    with transaction(factory) as s:
        toy = repo.get_competitor(s, "toy")
        plain = repo.get_competitor(s, "plain")
        assert jobs.allowed_tasks(s, toy)["shop_export"] is None
        assert "shop_stock_update" in jobs.allowed_tasks(s, toy)
        assert "shop_export" not in jobs.allowed_tasks(s, plain)
        with pytest.raises(jobs.JobRequestError) as exc:
            jobs.enqueue_job(s, plain, None, "shop_export", {"references": ["A1"]})
        assert exc.value.code == "shop_export_unsupported"
    monkeypatch.delenv("SHOPIFY_ACCESS_TOKEN")
    with transaction(factory) as s:
        assert jobs.allowed_tasks(s, repo.get_competitor(s, "toy"))["shop_export"] == "shop_export_not_configured"
    monkeypatch.setenv("SHOPIFY_ACCESS_TOKEN", "shpat_test")

    shop = FakeShop()
    monkeypatch.setattr(shop_tasks, "connect", lambda config: shop)
    env = Env(factory, config_dir)
    with transaction(factory) as s:
        competitor = repo.get_competitor(s, "toy")
        job = jobs.enqueue_job(s, competitor, env.configs["toy"], "shop_export", {"references": ["A1"]})
        assert job.estimate["products"] == 1 and job.estimate["credits"] == 0
        job_id = job.id
    assert env.run_all() == [job_id]
    job = env.job(job_id)
    assert job.status == "succeeded", job.error
    assert job.counters["products_created"] == 1 and job.counters["shop_requests"] == shop.requests
    assert job.progress["percent"] == 100.0
    assert stored(factory, "A1").job_id == job_id


def add_answer(factory, reference: str, **fields) -> None:
    with transaction(factory) as s:
        product_id = s.scalar(select(Product.id).where(Product.catalog_reference == reference))
        s.add(ApiPriceObservation(product_id=product_id, observed_at=utcnow(), source="antalis_stock_price", **fields))


def test_stock_update_job_sends_the_supplier_availability(factory, config_dir, monkeypatch):
    competitor_id = setup(factory, config_dir)
    shop = FakeShop()
    run(factory, competitor_id, shop, references=["A1", "A2"])
    monkeypatch.setattr(shop_tasks, "connect", lambda config: shop)
    add_answer(factory, "A1", available="Y")
    add_answer(factory, "A2", error_code="0001", error_message="error")  # the API failed: stock unknown
    env = Env(factory, config_dir)

    first = env.enqueue("shop_stock_update")
    assert env.job(first).estimate["products"] == 2
    env.run_all()
    job = env.job(first)
    assert job.status == "succeeded", job.error
    assert (job.counters["stock_updated"], job.counters["stock_unknown"]) == (1, 1)
    a1 = shop.listing("A1")
    assert (a1.tracked, a1.quantity) == (True, 1000)  # available: in_stock_quantity
    assert not shop.listing("A2").tracked
    row = stored(factory, "A1")
    assert (row.stock_tracked, row.stock_quantity) == (True, 1000) and row.stock_pushed_at is not None

    calls = shop.stock_calls
    second = env.enqueue("shop_stock_update")
    env.run_all()
    assert env.job(second).counters["stock_unchanged"] == 1 and shop.stock_calls == calls  # nothing sent

    add_answer(factory, "A1", available="N")
    third = env.enqueue("shop_stock_update", {"references": ["A1"]})
    env.run_all()
    assert env.job(third).counters["out_of_stock"] == 1 and a1.quantity == 0
    assert env.job(third).counters["products_selected"] == 1

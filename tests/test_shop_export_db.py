"""Shop export: service and worker job against an in-memory fake of the Shopware Admin API."""

from __future__ import annotations

from decimal import Decimal
from pathlib import Path
from typing import Any

import pytest
import yaml
from sqlalchemy import select, text

from competitor_catalog.core.config import load_competitor_configs
from competitor_catalog.db import repositories as repo
from competitor_catalog.db.models import Category, Product, WorkerJob
from competitor_catalog.db.session import transaction
from competitor_catalog.services import jobs, shop_export
from competitor_catalog.services.runs import utcnow
from competitor_catalog.services.shop_export import (
    STOREFRONT_TYPE_ID,
    ShopExport,
    ShopExportConfig,
    ShopExportOptions,
    tax_id_for,
)
from competitor_catalog.shopware import ShopwareError, stable_id
from tests.test_jobs_db import TOY_YAML, Env
from tests.toy_adapter import BASE

pytestmark = pytest.mark.db

SHOP_YAML = {**TOY_YAML, "options": {"shop_export": {"enabled": True, "category_skip_levels": 1}}}
CONFIG = ShopExportConfig(enabled=True, category_skip_levels=1)


class FakeShop:
    """Keeps the records written through the sync API; answers the searches the export makes."""

    MAPPINGS = {"product_category": ("categories", "categoryId"), "product_property": ("properties", "optionId")}

    def __init__(self, *, broken_urls: tuple[str, ...] = (), failing_products: tuple[str, ...] = ()):
        self.store: dict[str, dict[str, dict[str, Any]]] = {
            "currency": {"eur": {"id": "eur", "isoCode": "EUR"}},
            "sales_channel": {
                "sc": {"id": "sc", "typeId": STOREFRONT_TYPE_ID, "navigationCategoryId": "root", "languageId": "fr"}
            },
            "sales_channel_domain": {
                "d1": {"id": "d1", "url": "http://shop", "languageId": "fr", "snippetSetId": "en"}
            },
            "snippet_set": {"fr-set": {"id": "fr-set", "iso": "fr-FR"}},
        }
        self.config: dict[str, Any] = {}
        self.broken_urls = broken_urls
        self.failing_products = failing_products
        self.syncs: list[list[dict[str, Any]]] = []
        self.uploads: list[str] = []
        self.requests = 0

    def table(self, entity: str) -> dict[str, dict[str, Any]]:
        return self.store.setdefault(entity, {})

    # -- the client interface used by the export
    def search(self, entity: str, criteria: dict[str, Any] | None = None) -> list[dict[str, Any]]:
        criteria = criteria or {}
        if entity == "media_default_folder":
            return [{"id": "mdf", "entity": "product", "folder": {"id": "folder"}}]
        rows = list(self.table(entity).values())
        if "ids" in criteria:
            rows = [r for r in rows if r["id"] in criteria["ids"]]
        for f in criteria.get("filter", []):
            rows = [r for r in rows if r.get(f["field"]) == f["value"]]
        if entity == "sales_channel":
            rows = [{**r, "domains": list(self.table("sales_channel_domain").values())} for r in rows]
        return [dict(r) for r in rows]

    def existing_ids(self, entity: str, ids) -> set[str]:
        return set(ids) & set(self.table(entity))

    def sync(self, operations) -> None:
        ops = [op for op in operations if op.get("payload")]
        if not ops:
            return
        for op in ops:
            if op["entity"] == "product":
                for record in op["payload"]:
                    if record.get("productNumber") in self.failing_products:
                        raise ShopwareError("HTTP 400: product refused")
        self.syncs.append(ops)
        for op in ops:
            entity = op["entity"]
            for record in op["payload"]:
                if op["action"] == "upsert":
                    row = self.table(entity).setdefault(record["id"], {})
                    for key, value in record.items():
                        if entity == "product" and key in ("categories", "properties", "media"):
                            merged = {v["id"]: v for v in row.get(key, [])} | {v["id"]: v for v in value}
                            row[key] = list(merged.values())  # to-many associations are only added by an upsert
                        else:
                            row[key] = value
                elif entity in self.MAPPINGS:
                    key, field = self.MAPPINGS[entity]
                    product = self.table("product")[record["productId"]]
                    product[key] = [v for v in product.get(key, []) if v["id"] != record[field]]
                elif entity == "product_media":
                    for product in self.table("product").values():
                        product["media"] = [m for m in product.get("media", []) if m["id"] != record["id"]]

    def upload_media_from_url(self, media_id: str, url: str, *, file_name: str, extension: str) -> None:
        if any(b in url for b in self.broken_urls):
            raise ShopwareError("CONTENT__MEDIA_CANNOT_OPEN_SOURCE_STREAM_TO_READ")
        self.uploads.append(url)
        self.table("media")[media_id].update(hasFile=True, url=f"http://shop/media/{file_name}.{extension}")

    def request(self, method: str, path: str, **kwargs: Any) -> Any:
        if method == "GET":
            return dict(self.config)
        self.config.update(kwargs["json"]["null"])
        return None

    def close(self) -> None:
        pass

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        pass


@pytest.fixture
def config_dir(tmp_path: Path) -> Path:
    (tmp_path / "toy.yaml").write_text(yaml.safe_dump(SHOP_YAML), encoding="utf-8")
    plain = {**TOY_YAML, "key": "plain", "name": "Plain competitor"}
    (tmp_path / "plain.yaml").write_text(yaml.safe_dump(plain), encoding="utf-8")
    return tmp_path


@pytest.fixture(autouse=True)
def shop_credentials(monkeypatch):
    monkeypatch.setenv("SHOPWARE_URL", "http://shop")
    monkeypatch.setenv("SHOPWARE_CLIENT_ID", "SWIA")
    monkeypatch.setenv("SHOPWARE_CLIENT_SECRET", "secret")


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


def setup(factory, config_dir) -> int:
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


def test_export_creates_then_updates_without_duplicates(factory, config_dir):
    competitor_id = setup(factory, config_dir)
    shop = FakeShop()
    result = run(factory, competitor_id, shop, references=["A1", "A2", "NOPE"])

    assert result.status == "partial"  # NOPE is not in the scraped catalog
    assert result.counters["products_created"] == 2 and result.counters["not_found_references"] == ["NOPE"]
    assert "NOPE" in result.error
    a1 = shop.table("product")[stable_id("product", "A1")]
    assert a1["name"] == "Caisse A1" and a1["active"] is False and a1["stock"] == 0
    assert a1["price"] == [{"currencyId": "eur", "net": 0.81, "gross": 0.972, "linked": True}]
    assert shop.table("product")[stable_id("product", "A2")]["price"][0]["net"] == 0  # never priced
    assert result.counters["products_without_price"] == 1
    assert a1["minPurchase"] == 10 and a1["taxId"] == tax_id_for(Decimal(20))
    assert a1["coverId"] == a1["media"][0]["id"]
    assert "http://shop/media/fiche-technique-A1-1.pdf" in a1["description"]
    # one category (the top level is skipped), one property value shared by both products
    assert [c["name"] for c in shop.table("category").values()] == ["Caisses"]
    assert len(shop.table("property_group_option")) == 1
    # shop setup: French VAT, French storefront texts, cart line limit
    assert {t["taxRate"] for t in shop.table("tax").values()} == {20.0, 10.0, 5.5, 2.1}
    assert shop.table("sales_channel_domain")["d1"]["snippetSetId"] == "fr-set"
    assert shop.config["core.cart.maxQuantity"] == 100_000
    assert len(shop.uploads) == 4  # 2 images + 2 sheets

    # the shop owns the price and the active flag once the product exists
    a1["price"][0]["net"] = 1.5
    with transaction(factory) as s:
        p = s.scalar(select(Product).where(Product.catalog_reference == "A1"))
        p.title = "Caisse A1 renommée"
        p.images = [{"url": f"{BASE}/img/A1-new.jpg", "position": 0}]
    again = run(factory, competitor_id, shop, references=["A1"])
    assert again.status == "succeeded" and again.counters["products_updated"] == 1
    assert len(shop.table("product")) == 2
    assert a1["name"] == "Caisse A1 renommée" and a1["price"][0]["net"] == 1.5 and a1["active"] is False
    assert [m["mediaId"] for m in a1["media"]] == [stable_id("media", f"{BASE}/img/A1-new.jpg")]  # old image unlinked
    assert again.counters["media_reused"] == 1 and again.counters["media_uploaded"] == 1  # sheet kept, new image

    published = run(factory, competitor_id, shop, references=["A1", "A2"], activate=True, update_prices=True)
    assert a1["active"] is True and a1["price"][0]["net"] == 0.81
    a2 = shop.table("product")[stable_id("product", "A2")]
    assert a2["active"] is False  # never published at 0 EUR
    assert published.counters["products_kept_inactive_without_price"] == 1


def test_selection_failures_and_broken_media(factory, config_dir):
    competitor_id = setup(factory, config_dir)
    shop = FakeShop(broken_urls=("/pdf/A2",), failing_products=("A1",))
    result = run(factory, competitor_id, shop)  # every active product: A1 and A2, not the missing OLD
    assert result.status == "partial"
    assert result.counters["products_failed"] == 1 and result.counters["products_created"] == 1
    assert result.counters["failures"][0]["reference"] == "A1"
    assert result.counters["media_failed"] == 1
    a2 = shop.table("product")[stable_id("product", "A2")]
    assert "Documentation" not in a2["description"]  # the sheet could not be stored: no dead link

    shop = FakeShop()
    run(factory, competitor_id, shop, include_missing=True)
    assert stable_id("product", "OLD") in shop.table("product")


def test_task_availability_and_job(factory, config_dir, monkeypatch):
    setup(factory, config_dir)
    with transaction(factory) as s:
        toy = repo.get_competitor(s, "toy")
        plain = repo.get_competitor(s, "plain")
        assert jobs.allowed_tasks(s, toy)["shop_export"] is None
        assert "shop_export" not in jobs.allowed_tasks(s, plain)
        with pytest.raises(jobs.JobRequestError) as exc:
            jobs.enqueue_job(s, plain, None, "shop_export", {"references": ["A1"]})
        assert exc.value.code == "shop_export_unsupported"
    monkeypatch.delenv("SHOPWARE_CLIENT_SECRET")
    with transaction(factory) as s:
        assert jobs.allowed_tasks(s, repo.get_competitor(s, "toy"))["shop_export"] == "shop_export_not_configured"
    monkeypatch.setenv("SHOPWARE_CLIENT_SECRET", "secret")

    shop = FakeShop()
    monkeypatch.setattr(shop_export, "make_client", lambda config: shop)
    env = Env(factory, config_dir)
    with transaction(factory) as s:
        competitor = repo.get_competitor(s, "toy")
        job = jobs.enqueue_job(s, competitor, env.configs["toy"], "shop_export", {"references": ["A1"]})
        assert job.estimate["products"] == 1 and job.estimate["credits"] == 0
        job_id = job.id
    assert env.run_all() == [job_id]
    with transaction(factory) as s:
        job = s.get(WorkerJob, job_id)
        assert job.status == "succeeded", job.error
        assert job.counters["products_created"] == 1
        assert job.progress["percent"] == 100.0
    assert stable_id("product", "A1") in shop.table("product")

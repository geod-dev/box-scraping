"""Worker task ``shop_export``: the scraped reference products listed in the shop.

Each selected product (Antalis references, a category, or both) becomes a listing built from
everything the scraper knows (:func:`competitor_catalog.shop.listing.build_listing`), created or
updated through the :class:`~competitor_catalog.shop.model.ShopGateway`. Where it lives is kept
in ``shop_listings``; a product the shop already sells under the same SKU is adopted, not
duplicated.

The export owns the content and rewrites it every time: title, description (characteristics and
technical sheets included), vendor, product type, images, collections, SKU, weight and the
``antalis`` metafields. The status and the price belong to the shop once the product exists: a
new product is a draft at the catalog price (placeholder) unless the options say otherwise, and
the export never activates a product it has no price for.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any

from sqlalchemy import Select, delete, func, select
from sqlalchemy.orm import Session, sessionmaker

from competitor_catalog.db import repositories as repo
from competitor_catalog.db.models import Category, Product, ShopListing, ShopPrice
from competitor_catalog.db.session import transaction
from competitor_catalog.services import pricing
from competitor_catalog.services.api_price_refresh import has_api_price
from competitor_catalog.services.runs import RunObserver
from competitor_catalog.services.shop_tasks import ShopTaskError, ShopTaskResult, Tally, listing_ref
from competitor_catalog.shop.config import ShopConfig
from competitor_catalog.shop.listing import CategoryNode, build_listing, description_html
from competitor_catalog.shop.model import (
    Collection,
    Listing,
    ListingNotFound,
    ListingRef,
    ListingWrite,
    Price,
    ShopAuthError,
    ShopError,
    ShopGateway,
    Status,
)

log = logging.getLogger(__name__)

STEP = "export_products"
MAX_CONSECUTIVE_FAILURES = 5


@dataclass
class ShopExportOptions:
    references: list[str] = field(default_factory=list)  # catalog references (Antalis product numbers)
    category: str | None = None  # category id, external id or URL: the whole subtree
    limit: int | None = None
    include_missing: bool = False  # also products no longer seen on the site
    activate: bool = False  # publish the exported products that have a price (new ones are drafts otherwise)
    update_prices: bool = False  # also overwrite the price of products already in the shop

    def __post_init__(self) -> None:
        self.references = [str(r).strip() for r in self.references if str(r).strip()]


@dataclass(frozen=True)
class Terms:
    """The status and price one export writes (None: kept as they are in the shop)."""

    status: Status | None
    price: Price | None


def terms(listing: Listing, *, is_new: bool, options: ShopExportOptions) -> Terms:
    placeholder = listing.placeholder_price
    price = placeholder if is_new or options.update_prices else None
    if options.activate and placeholder is not None:
        return Terms("active", price)
    return Terms("draft" if is_new else None, price)


def select_products_stmt(session: Session, competitor_id: int, options: ShopExportOptions) -> Select[tuple[Product]]:
    # only the products with an Antalis customer price (pricing API) go to the shop: the web prices
    # cannot be ordered
    stmt = select(Product).where(
        Product.competitor_id == competitor_id, Product.catalog_reference.is_not(None), has_api_price()
    )
    if not options.include_missing:
        stmt = stmt.where(Product.status == "active")
    if options.category:
        category = repo.find_category_by_any(session, competitor_id, str(options.category))
        if category is None:
            raise ShopTaskError("invalid_options", f"unknown category {options.category!r}")
        stmt = stmt.where(Product.id.in_(repo.category_scope_product_ids([category.id])))
    if options.references:
        stmt = stmt.where(Product.catalog_reference.in_(options.references))
    stmt = stmt.order_by(Product.id)
    if options.limit:
        stmt = stmt.limit(options.limit)
    return stmt


def count_selection(session: Session, competitor_id: int, options: dict[str, Any]) -> int:
    allowed = ShopExportOptions.__dataclass_fields__
    built = ShopExportOptions(**{k: v for k, v in options.items() if k in allowed})
    try:
        stmt = select_products_stmt(session, competitor_id, built)
    except ShopTaskError:
        return 0
    return session.scalar(select(func.count()).select_from(stmt.subquery())) or 0


@dataclass(frozen=True)
class _Item:
    """One selected product, read from the database before the export calls the shop."""

    product_id: int
    listing: Listing
    link: ShopListing | None


class ShopExport:
    def __init__(
        self,
        factory: sessionmaker[Session],
        competitor_id: int,
        shop: ShopGateway,
        config: ShopConfig,
        observer: RunObserver | None = None,
        *,
        job_id: int | None = None,
    ):
        self.factory = factory
        self.competitor_id = competitor_id
        self.shop = shop
        self.config = config
        self.observer = observer or RunObserver()
        self.job_id = job_id
        self.tally = Tally()
        self.not_found: list[str] = []
        self._collections: dict[str, str] = {}  # handle -> shop id, for this run

    def run(self, options: ShopExportOptions | None = None) -> ShopTaskResult:
        options = options or ShopExportOptions()
        items = self._load(options)
        counters = self.tally.counters
        counters["products_selected"] = len(items)
        counters["references_not_found"] = len(self.not_found)
        self.observer.progress(STEP, 0, len(items))

        consecutive = done = 0
        for item in items:
            self.observer.check_stop()
            try:
                self._export(item, options)
                consecutive = 0
            except ShopAuthError:
                raise
            except ShopError as exc:
                consecutive += 1
                self.tally.fail("products_failed", item.listing.reference, str(exc))
                log.warning("shop export of %s failed: %s", item.listing.reference, exc)
            done += 1
            self.observer.checkpoint(self._snapshot(), 0)
            self.observer.progress(STEP, done, len(items))
            if consecutive >= MAX_CONSECUTIVE_FAILURES:
                self.tally.last_error = f"{consecutive} products failed in a row; last: {self.tally.last_error}"
                break

        return self.tally.result(
            done=counters["products_created"] + counters["products_updated"],
            failed=counters["products_failed"],
            incomplete=bool(self.not_found) or done < len(items),
            error=self.tally.last_error or self._not_found_error(),
            not_found_references=self.not_found[:20],
        )

    def _snapshot(self) -> dict[str, Any]:
        return self.tally.snapshot(not_found_references=self.not_found[:20])

    def _not_found_error(self) -> str | None:
        if not self.not_found:
            return None
        listed = ", ".join(self.not_found[:10])
        return f"{len(self.not_found)} reference(s) not in the scraped catalog or without API price: {listed}"

    # ------------------------------------------------------------------ database
    def _load(self, options: ShopExportOptions) -> list[_Item]:
        with transaction(self.factory) as session:
            vat_percent = pricing.load_settings(session)[0].vat_percent
            products = list(session.scalars(select_products_stmt(session, self.competitor_id, options)))
            links = {
                row.product_id: row
                for row in session.scalars(
                    select(ShopListing).where(ShopListing.product_id.in_([p.id for p in products]))
                )
            }
            items = [
                _Item(
                    p.id,
                    build_listing(
                        p,
                        _category_path(session, p.category_id),
                        repo.latest_observations(session, p.id),
                        self.config,
                        vat_percent=vat_percent,
                    ),
                    links.get(p.id),
                )
                for p in products
            ]
            session.expunge_all()
        found = {item.listing.reference for item in items}
        self.not_found = [r for r in dict.fromkeys(options.references) if r not in found]
        return items

    def _store(self, item: _Item, ref: ListingRef, documents: dict[str, dict[str, Any]]) -> None:
        with transaction(self.factory) as session:
            row = session.get(ShopListing, item.product_id) or ShopListing(product_id=item.product_id)
            if row.shop_variant_id != ref.variant_id:  # a listing new to us: nothing was sent to it yet
                row.stock_tracked, row.stock_quantity, row.stock_pushed_at = False, None, None
                session.execute(delete(ShopPrice).where(ShopPrice.product_id == item.product_id))
            row.shop_product_id = ref.product_id
            row.shop_variant_id = ref.variant_id
            row.shop_inventory_item_id = ref.inventory_item_id
            row.image_urls = [image.url for image in item.listing.images]
            row.documents = documents
            row.exported_at = datetime.now(UTC)
            row.job_id = self.job_id
            session.add(row)

    # ------------------------------------------------------------------ one product
    def _export(self, item: _Item, options: ShopExportOptions) -> None:
        listing, link = item.listing, item.link
        documents = self._documents(listing, link)
        links = [(documents[d.url]["url"], d.title) for d in listing.documents if documents.get(d.url, {}).get("url")]
        description = description_html(listing, links)
        collection_ids = tuple(self._collection_id(c) for c in listing.collections)
        ref = listing_ref(link) if link else self.shop.find(listing.sku)
        sent_images = link.image_urls if link else None
        try:
            saved = self._save(listing, ref, sent_images, description, collection_ids, options)
        except ListingNotFound:
            if link is None:
                raise
            self.tally.counters["products_relisted"] += 1  # deleted in the shop since its last export
            ref, sent_images = self.shop.find(listing.sku), None
            saved = self._save(listing, ref, sent_images, description, collection_ids, options)
        self._store(item, saved, documents)

        counters = self.tally.counters
        counters["products_created" if ref is None else "products_updated"] += 1
        counters["products_adopted"] += int(link is None and ref is not None)
        counters["documents_linked"] += len(links)
        if listing.placeholder_price is None:
            counters["products_without_price"] += 1
            counters["products_kept_unpublished_without_price"] += int(options.activate)

    def _save(
        self,
        listing: Listing,
        ref: ListingRef | None,
        sent_images: list[str] | None,
        description: str,
        collection_ids: tuple[str, ...],
        options: ShopExportOptions,
    ) -> ListingRef:
        decided = terms(listing, is_new=ref is None, options=options)
        return self.shop.save(
            ListingWrite(
                listing=listing,
                description_html=description,
                collection_ids=collection_ids,
                ref=ref,
                images=sent_images != [image.url for image in listing.images],
                status=decided.status,
                price=decided.price,
            )
        )

    def _collection_id(self, collection: Collection) -> str:
        if collection.handle not in self._collections:
            collection_id, created = self.shop.ensure_collection(collection)
            self._collections[collection.handle] = collection_id
            self.tally.counters["collections_created"] += int(created)
        return self._collections[collection.handle]

    def _documents(self, listing: Listing, link: ShopListing | None) -> dict[str, dict[str, Any]]:
        """Source URL -> {file_id, url} of the listing's documents, hosting the new ones. A
        document still processed by the shop is linked by a later export."""
        stored = {url: value for url, value in (link.documents if link else {}).items() if isinstance(value, dict)}
        wanted = listing.documents
        ready = {d.url: stored[d.url] for d in wanted if (stored.get(d.url) or {}).get("url")}
        pending = {d.url: stored[d.url]["file_id"] for d in wanted if d.url not in ready and d.url in stored}
        new = [d for d in wanted if d.url not in ready and d.url not in pending]
        result = {**ready, **{url: {"file_id": file_id, "url": None} for url, file_id in pending.items()}}
        if not (new or pending):
            return result
        try:
            hosted = self.shop.host_documents(new, pending)
        except ShopAuthError:
            raise
        except ShopError as exc:
            self.tally.counters["documents_failed"] += len(new)
            log.warning("documents of %s could not be hosted: %s", listing.reference, exc)
            return result
        result.update({url: {"file_id": h.file_id, "url": h.url} for url, h in hosted.items()})
        self.tally.counters["documents_uploaded"] += len(new)
        return result


def _category_path(session: Session, category_id: int | None) -> list[CategoryNode]:
    path: list[CategoryNode] = []
    seen: set[int] = set()
    while category_id is not None and category_id not in seen:
        seen.add(category_id)
        category = session.get(Category, category_id)
        if category is None:
            break
        path.append(CategoryNode(category.url, category.name))
        category_id = category.parent_id
    return list(reversed(path))

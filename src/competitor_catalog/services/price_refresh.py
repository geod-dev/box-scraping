"""Operation B: refresh of already known products from their detail pages.

Visits the stored product detail URLs (no category crawl), extracts the current price
tiers with the adapter's price parser and appends observations through the same
persistence function as the catalog sync. The page is the full product page, so its
descriptions, characteristics and images are re-parsed too (``update_details``, on by
default: no extra request). A details parse error only adds a warning: the prices are
still recorded.
"""

from __future__ import annotations

import logging
from collections.abc import Sequence
from dataclasses import dataclass, field
from datetime import timedelta
from typing import Any

from sqlalchemy.orm import Session, sessionmaker

from competitor_catalog.core.adapter import CompetitorAdapter
from competitor_catalog.core.errors import PageError
from competitor_catalog.core.types import ProductData, ProductPricePage
from competitor_catalog.db import repositories as repo
from competitor_catalog.db.models import Product
from competitor_catalog.db.session import transaction
from competitor_catalog.http.base import FatalFetchError, FetchedPage, Fetcher, FetchError, TargetGoneError
from competitor_catalog.services.runs import RunObserver, RunStopped, RunTracker, utcnow

log = logging.getLogger(__name__)

_Identified = ProductData | ProductPricePage  # what a page yields per product (both carry url + catalog_reference)


class SelectionError(ValueError):
    pass


@dataclass
class PriceRefreshOptions:
    category: str | None = None  # category id, external id or URL: the whole subtree is refreshed
    references: list[str] = field(default_factory=list)
    retry_failed_run_id: int | None = None  # only products that failed in that run
    skip_fresh_hours: float | None = None  # skip products priced less than N hours ago
    include_missing: bool = False
    update_details: bool = True
    limit: int | None = None


@dataclass
class PriceRefreshResult:
    run_id: int
    status: str
    counters: dict[str, int]
    product_ids: list[int]


class PriceRefresh:
    def __init__(
        self,
        adapter: CompetitorAdapter,
        fetcher: Fetcher,
        factory: sessionmaker[Session],
        competitor_id: int,
        observer: RunObserver | None = None,
    ):
        self.adapter = adapter
        self.fetcher = fetcher
        self.factory = factory
        self.competitor_id = competitor_id
        self.observer = observer or RunObserver()

    def select_products(self, options: PriceRefreshOptions) -> list[Product]:
        with transaction(self.factory) as session:
            category_ids = None
            if options.category:
                category = repo.find_category_by_any(session, self.competitor_id, options.category)
                if category is None:
                    raise SelectionError(f"unknown category {options.category!r}")
                category_ids = [category.id]
            product_ids = None
            if options.retry_failed_run_id is not None:
                product_ids = repo.failed_product_ids(session, self.competitor_id, options.retry_failed_run_id)
            fresher_than = (
                utcnow() - timedelta(hours=options.skip_fresh_hours) if options.skip_fresh_hours is not None else None
            )
            stmt = repo.select_products_for_price_refresh(
                self.competitor_id,
                category_ids=category_ids,
                references=options.references or None,
                product_ids=product_ids,
                include_missing=options.include_missing,
                fresher_than=fresher_than,
                limit=options.limit,
            )
            return list(session.scalars(stmt))

    def run(self, options: PriceRefreshOptions | None = None) -> PriceRefreshResult:
        options = options or PriceRefreshOptions()
        products = self.select_products(options)
        tracker = RunTracker(self.factory, self.competitor_id, "price_refresh", self.observer)
        params: dict[str, Any] = {
            "category": options.category,
            "references": options.references,
            "retry_failed_run_id": options.retry_failed_run_id,
            "skip_fresh_hours": options.skip_fresh_hours,
            "include_missing": options.include_missing,
            "update_details": options.update_details,
            "limit": options.limit,
            "selected_products": len(products),
        }
        run_id = tracker.start(params, full_scope=False)
        status, error = "failed", None
        failures = 0
        try:
            self.observer.progress("refresh_prices", 0, len(products))
            done = 0
            for url, group in _group_by_url(products).items():
                self.observer.check_stop()
                try:
                    failures += self._refresh_page(tracker, url, group, options)
                except FatalFetchError:
                    raise
                except Exception as exc:  # isolate unexpected errors (parser bug...): the whole page failed
                    log.exception("unexpected error while refreshing %s", url)
                    for product in group:
                        tracker.bump(products_failed=1)
                        tracker.add_item_tx(
                            item_type="product", url=url, status="failed", product_id=product.id, error=exc
                        )
                    failures += len(group)
                previous, done = done, done + len(group)
                if done // 10 > previous // 10:
                    log.info("price refresh %d/%d", done, len(products))
                tracker.flush(_credits(self.fetcher))
                self.observer.progress("refresh_prices", done, len(products))
            status = "succeeded" if failures == 0 else "partial"
            if options.update_details:  # a product may have moved to another category
                with transaction(self.factory) as session:
                    repo.refresh_category_roles(session, self.competitor_id)
        except FatalFetchError as exc:
            error = f"fatal fetch error: {exc}"
            log.error(error)
        except KeyboardInterrupt:
            status, error = "aborted", "interrupted by user"
            raise
        except RunStopped as exc:
            status, error = "aborted", f"stopped: {exc}"
            raise
        except Exception as exc:
            error = f"{type(exc).__name__}: {exc}"
            log.exception("price refresh run #%s crashed", run_id)
            raise
        finally:
            tracker.finish(status, error=error, credits_used=_credits(self.fetcher))
        return PriceRefreshResult(run_id, status, tracker.snapshot(), [p.id for p in products])

    def _refresh_page(self, tracker: RunTracker, url: str, group: list[Product], options: PriceRefreshOptions) -> int:
        """Fetches the page of ``group`` (products sharing one URL) once and refreshes each of them.

        Returns the number of products that failed.
        """

        def failed(product: Product, status: str, exc: BaseException, http_status: int | None = None) -> None:
            tracker.bump(products_failed=1)
            tracker.add_item_tx(
                item_type="product",
                url=url,
                status=status,
                product_id=product.id,
                error=exc,
                http_status=http_status,
            )

        try:
            page = self.fetcher.fetch(url)
            tracker.bump(pages_fetched=1)
        except FatalFetchError:
            raise
        except TargetGoneError as exc:
            tracker.bump(pages_failed=1)
            for product in group:
                failed(product, "not_found", exc, exc.status_code)
            return len(group)
        except FetchError as exc:
            tracker.bump(pages_failed=1)
            for product in group:
                failed(product, "failed", exc, exc.status_code)
            return len(group)

        try:
            price_pages = self.adapter.parse_price_pages(page)
        except PageError as exc:
            tracker.bump(pages_failed=1)
            for product in group:
                failed(product, "failed", exc)
            return len(group)
        details_items: list[ProductData] = []
        details_warning = None
        if options.update_details:
            try:
                details_items = self.adapter.parse_products(page)
            except PageError as exc:
                details_warning = f"details not updated: {exc}"

        failures = 0
        for product in group:
            price_page = _find_product(price_pages, product)
            if price_page is None:
                # Variant gone from the page (or redirected): never attach the prices of another one to ours.
                failures += 1
                failed(product, "failed", _identity_error(product, price_pages, url))
                continue
            details = _find_product(details_items, product)
            if details is None and len(price_pages) == 1 and len(details_items) == 1:
                details = details_items[0]
            try:
                self._store_prices(tracker, product, page, price_page, details, details_warning)
            except FatalFetchError:
                raise
            except Exception as exc:  # isolate unexpected errors (DB constraint...): the siblings are kept
                log.exception("unexpected error while refreshing %s", product.url)
                failures += 1
                failed(product, "failed", exc)
        return failures

    def _store_prices(
        self,
        tracker: RunTracker,
        product: Product,
        page: FetchedPage,
        price_page: ProductPricePage,
        details: ProductData | None,
        details_warning: str | None,
    ) -> None:
        snapshot = price_page.prices
        warnings = list(snapshot.warnings)
        if details_warning:
            warnings.append(details_warning)
        with transaction(self.factory) as session:
            db_product = session.get(Product, product.id)
            if details is not None:
                category = (
                    repo.find_category(session, self.competitor_id, details.category) if details.category else None
                )
                repo.upsert_product(
                    session,
                    self.competitor_id,
                    details,
                    category_id=category.id if category else None,
                    run_id=tracker.run_id,
                    now=utcnow(),
                    mark_seen=False,  # catalog presence is the catalog sync's business
                )
            count = repo.record_price_snapshot(
                session, db_product, snapshot, run_id=tracker.run_id, observed_at=page.fetched_at
            )
            if not snapshot.price_found:
                warnings.append(f"no price: {snapshot.reason}")
            tracker.add_item(
                session,
                item_type="product",
                url=product.url,
                status="succeeded" if snapshot.price_found else "no_price",
                product_id=product.id,
                warnings=warnings,
            )
        tracker.bump(
            products_seen=1,
            observations_created=count,
            products_without_price=int(not snapshot.price_found),
            products_updated=int(details is not None),
        )


def _group_by_url(products: list[Product]) -> dict[str, list[Product]]:
    """Products sharing a URL (the variants of one page), in selection order."""
    groups: dict[str, list[Product]] = {}
    for product in products:
        groups.setdefault(product.url, []).append(product)
    return groups


def _find_product(items: Sequence[_Identified], product: Product) -> _Identified | None:
    """The item of a page that is ``product``: same catalog reference, or same URL when it has none."""
    if product.catalog_reference:
        return next((item for item in items if item.catalog_reference == product.catalog_reference), None)
    return next((item for item in items if item.url == product.url), None)


def _identity_error(product: Product, price_pages: list[ProductPricePage], url: str) -> PageError:
    if len(price_pages) == 1:
        return PageError(
            f"identity mismatch: expected {product.catalog_reference}, page shows "
            f"{price_pages[0].catalog_reference} ({price_pages[0].url})"
        )
    return PageError(f"identity mismatch: expected {product.catalog_reference}, not on the page ({url})")


def _credits(fetcher: Fetcher) -> int | None:
    stats = getattr(fetcher, "stats", None)
    return getattr(stats, "credits_used", None)

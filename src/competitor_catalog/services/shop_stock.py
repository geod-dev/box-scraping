"""Worker task ``shop_stock_update``: the supplier's availability sent to the shop as stock.

The quantity of each listed product (``shop_listings``) comes from the latest answer of the
supplier's pricing API (``api_price_observations``, task ``api_price_refresh``), read by
:func:`available_quantity`. A product without a usable answer keeps its shop stock; a product the
shop does not track yet starts being tracked (not sellable beyond its stock) with the first
quantity sent. A quantity equal to the one last sent is not sent again, unless ``force``.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import UTC, date, datetime
from decimal import Decimal, InvalidOperation

from sqlalchemy import select
from sqlalchemy.orm import Session, sessionmaker

from competitor_catalog.db.models import ApiPriceObservation, Product, ShopListing
from competitor_catalog.db.session import transaction
from competitor_catalog.services.api_price_refresh import latest_api_prices
from competitor_catalog.services.runs import RunObserver
from competitor_catalog.services.shop_tasks import ShopTaskResult, Tally, listing_ref
from competitor_catalog.shop.config import ShopConfig
from competitor_catalog.shop.model import ShopGateway, StockChange

STEP = "update_stock"
BATCH = 250  # quantities per call of the gateway
NOT_AVAILABLE = "0016"  # Antalis error code: product not available


def available_quantity(answer: ApiPriceObservation | None, in_stock_quantity: int) -> int | None:
    """What the supplier can deliver according to its latest answer; None when it does not say.

    * not available (answer ``N``, or the line refused with ``0016``): 0;
    * partially available (``P``): what is available on the first date answered (the requested
      delivery date); the later lines say when the rest comes, e.g. 0 tomorrow and 18 next month;
    * available (``Y``): ``in_stock_quantity``, since the supplier confirms the quantity asked
      (one sales unit), not its stock level;
    * no answer, another error, another value: unknown.
    """
    if answer is None:
        return None
    if answer.error_code == NOT_AVAILABLE or (answer.error_code is None and answer.available == "N"):
        return 0
    if answer.error_code is not None:
        return None
    if answer.available == "Y":
        return in_stock_quantity
    if answer.available == "P":
        return _available_first(answer.details.get("availability") if answer.details else None)
    return None


def _available_first(lines: object) -> int:
    """The quantity of the earliest availability lines: the requested delivery date."""
    dated: list[tuple[date, Decimal]] = []
    for line in lines if isinstance(lines, list) else []:
        try:
            when = datetime.fromisoformat(str(line["available_date"])).date()
            dated.append((when, Decimal(str(line.get("available_qty") or 0))))
        except (KeyError, TypeError, ValueError, InvalidOperation, AttributeError):
            continue
    if not dated:
        return 0
    first = min(when for when, _ in dated)
    return max(int(sum(qty for when, qty in dated if when == first)), 0)


@dataclass
class ShopStockOptions:
    references: list[str] = field(default_factory=list)  # empty = every listed product
    limit: int | None = None
    force: bool = False  # also send the quantities equal to the ones last sent

    def __post_init__(self) -> None:
        self.references = [str(r).strip() for r in self.references if str(r).strip()]
        if self.limit is not None and int(self.limit) < 1:
            raise ValueError("limit must be at least 1")


@dataclass(frozen=True)
class _Item:
    product_id: int
    reference: str
    change: StockChange


class ShopStockUpdate:
    def __init__(
        self,
        factory: sessionmaker[Session],
        competitor_id: int,
        shop: ShopGateway,
        config: ShopConfig,
        observer: RunObserver | None = None,
    ):
        self.factory = factory
        self.competitor_id = competitor_id
        self.shop = shop
        self.config = config
        self.observer = observer or RunObserver()
        self.tally = Tally()

    def run(self, options: ShopStockOptions | None = None) -> ShopTaskResult:
        options = options or ShopStockOptions()
        todo = self._select(options)
        counters = self.tally.counters
        self.observer.progress(STEP, 0, len(todo))
        for start in range(0, len(todo), BATCH):
            self.observer.check_stop()
            batch = todo[start : start + BATCH]
            refused = {f.ref: f.message for f in self.shop.set_stock([item.change for item in batch])}
            for item in batch:
                if item.change.ref in refused:
                    self.tally.fail("stock_failed", item.reference, refused[item.change.ref])
            self._record([item for item in batch if item.change.ref not in refused])
            counters["stock_updated"] += len(batch) - len(refused)
            self.observer.checkpoint(self.tally.snapshot(), 0)
            self.observer.progress(STEP, start + len(batch), len(todo))
        return self.tally.result(done=counters["stock_updated"], failed=counters["stock_failed"])

    def _select(self, options: ShopStockOptions) -> list[_Item]:
        counters = self.tally.counters
        stmt = (
            select(ShopListing, Product.catalog_reference)
            .join(Product, Product.id == ShopListing.product_id)
            .where(Product.competitor_id == self.competitor_id)
            .order_by(ShopListing.product_id)
        )
        if options.references:
            stmt = stmt.where(Product.catalog_reference.in_(options.references))
        if options.limit:
            stmt = stmt.limit(int(options.limit))
        with transaction(self.factory) as session:
            rows = list(session.execute(stmt).tuples())
            answers = latest_api_prices(session, [listing.product_id for listing, _ in rows])
            session.expunge_all()

        counters["products_selected"] = len(rows)
        todo = []
        for listing, reference in rows:
            quantity = available_quantity(answers.get(listing.product_id), self.config.in_stock_quantity)
            if quantity is None:
                counters["stock_unknown"] += 1
            elif not options.force and listing.stock_tracked and listing.stock_quantity == quantity:
                counters["stock_unchanged"] += 1
            else:
                counters["out_of_stock"] += int(quantity == 0)
                change = StockChange(listing_ref(listing), quantity, track=not listing.stock_tracked)
                todo.append(_Item(listing.product_id, str(reference), change))
        return todo

    def _record(self, items: list[_Item]) -> None:
        if not items:
            return
        now = datetime.now(UTC)
        with transaction(self.factory) as session:
            for item in items:
                listing = session.get(ShopListing, item.product_id)
                if listing is not None:
                    listing.stock_tracked = True
                    listing.stock_quantity = item.change.quantity
                    listing.stock_pushed_at = now

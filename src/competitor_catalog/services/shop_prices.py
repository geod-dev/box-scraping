"""Worker task ``shop_price_update``: the selling prices of the pricing rule sent to the shop.

The prices are computed with the saved rule (:mod:`competitor_catalog.services.pricing`) for the
active reference products, and sent to the ones listed in the shop (``shop_listings``, written by
``shop_export``; the others are counted, never created here), with the customer cost of the
pricing API as the shop's unit cost. A price equal to the one last sent (``shop_prices``) is not
sent again, unless ``force``. Products without a price (no cost and no competitor price) keep
their shop price.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import UTC, datetime

from sqlalchemy import select
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.orm import Session, sessionmaker

from competitor_catalog.db.models import ShopListing, ShopPrice
from competitor_catalog.db.session import transaction
from competitor_catalog.services import pricing
from competitor_catalog.services.runs import RunObserver
from competitor_catalog.services.shop_tasks import ShopTaskResult, Tally, listing_ref
from competitor_catalog.shop.model import Price, PriceChange, ShopGateway

STEP = "update_prices"
BATCH = 100  # prices per call of the gateway (progress, stop and checkpoint between them)


@dataclass
class ShopPriceOptions:
    references: list[str] = field(default_factory=list)  # empty = every reference product
    limit: int | None = None
    force: bool = False  # also send the prices equal to the ones last sent

    def __post_init__(self) -> None:
        self.references = [str(r).strip() for r in self.references if str(r).strip()]
        if self.limit is not None and int(self.limit) < 1:
            raise ValueError("limit must be at least 1")


class ShopPriceUpdate:
    def __init__(
        self,
        factory: sessionmaker[Session],
        shop: ShopGateway,
        observer: RunObserver | None = None,
        *,
        job_id: int | None = None,
    ):
        self.factory = factory
        self.shop = shop
        self.observer = observer or RunObserver()
        self.job_id = job_id
        self.tally = Tally()

    def run(self, options: ShopPriceOptions | None = None) -> ShopTaskResult:
        options = options or ShopPriceOptions()
        counters = self.tally.counters
        with transaction(self.factory) as session:
            settings, _ = pricing.load_settings(session)
            quotes = pricing.quote_all(session, settings, references=options.references or None)
            if options.limit:
                quotes = quotes[: int(options.limit)]
            ids = [q.product_id for q in quotes]
            listings = {
                r.product_id: r for r in session.scalars(select(ShopListing).where(ShopListing.product_id.in_(ids)))
            }
            sent = {
                r.product_id: r.net_price
                for r in session.scalars(select(ShopPrice).where(ShopPrice.product_id.in_(ids)))
            }
            session.expunge_all()

        counters["products_selected"] = len(quotes)
        todo: list[tuple[pricing.PriceQuote, PriceChange]] = []
        for q in quotes:
            if q.price is None or q.gross_price is None:
                counters["products_without_price"] += 1
                continue
            counters[f"rule_{q.rule}"] += 1
            if q.product_id not in listings:
                counters["products_not_in_shop"] += 1
            elif not options.force and sent.get(q.product_id) == q.price:
                counters["prices_unchanged"] += 1
            else:
                cost = q.cost if q.cost_source == "api" else None  # a list price is not a cost
                todo.append((q, PriceChange(listing_ref(listings[q.product_id]), Price(q.price, q.gross_price), cost)))

        self.observer.progress(STEP, 0, len(todo))
        for start in range(0, len(todo), BATCH):
            self.observer.check_stop()
            batch = todo[start : start + BATCH]
            refused = {f.ref: f.message for f in self.shop.set_prices([change for _, change in batch])}
            for q, change in batch:
                if change.ref in refused:
                    self.tally.fail("prices_failed", q.reference, refused[change.ref])
            self._record([q for q, change in batch if change.ref not in refused])
            counters["prices_updated"] += len(batch) - len(refused)
            self.observer.checkpoint(self.tally.snapshot(), 0)
            self.observer.progress(STEP, start + len(batch), len(todo))
        return self.tally.result(done=counters["prices_updated"], failed=counters["prices_failed"])

    def _record(self, quotes: list[pricing.PriceQuote]) -> None:
        if not quotes:
            return
        now = datetime.now(UTC)
        rows = [
            {
                "product_id": q.product_id,
                "net_price": q.price,
                "gross_price": q.gross_price,
                "rule": q.rule,
                "details": {
                    "explanation": q.explanation,
                    "cost": str(q.cost) if q.cost is not None else None,
                    "cost_source": q.cost_source,
                    "reference_price": str(q.reference_price) if q.reference_price is not None else None,
                    "competitors_used": q.competitors_used,
                },
                "pushed_at": now,
                "job_id": self.job_id,
            }
            for q in quotes
        ]
        stmt = insert(ShopPrice).values(rows)
        stmt = stmt.on_conflict_do_update(
            index_elements=[ShopPrice.product_id],
            set_={c: stmt.excluded[c] for c in ("net_price", "gross_price", "rule", "details", "pushed_at", "job_id")},
        )
        with transaction(self.factory) as session:
            session.execute(stmt)

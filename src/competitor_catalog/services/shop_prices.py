"""Worker task ``shop_price_update``: push the selling prices of the pricing rule to the shop.

The prices are computed with the saved rule (:mod:`competitor_catalog.services.pricing`) for
the active reference products, and written to the products that already exist in the shop
(created by ``shop_export``; the others are counted, never created here). A price equal to the
one last pushed (``shop_prices``) is not sent again, unless ``force``. Products without a
price (no cost and no competitor price) keep their shop price.
"""

from __future__ import annotations

import logging
from collections import Counter
from dataclasses import dataclass, field
from datetime import UTC, datetime
from decimal import ROUND_HALF_UP, Decimal
from typing import Any

from sqlalchemy import select
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.orm import sessionmaker

from competitor_catalog.db.models import ShopPrice
from competitor_catalog.db.session import transaction
from competitor_catalog.services import pricing
from competitor_catalog.services.runs import RunObserver
from competitor_catalog.services.shop_export import ShopExportConfig, ShopExportError
from competitor_catalog.shopware import ShopwareAuthError, ShopwareClient, ShopwareError, stable_id

log = logging.getLogger(__name__)

STEP = "update_prices"
BATCH = 100
SAMPLES = 20


@dataclass
class ShopPriceOptions:
    references: list[str] = field(default_factory=list)  # empty = every reference product
    limit: int | None = None
    force: bool = False  # also send the prices equal to the last pushed ones

    def __post_init__(self) -> None:
        self.references = [str(r).strip() for r in self.references if str(r).strip()]
        if self.limit is not None and int(self.limit) < 1:
            raise ValueError("limit must be at least 1")


@dataclass
class ShopPriceResult:
    status: str
    counters: dict[str, Any]
    error: str | None = None


class ShopPriceUpdate:
    def __init__(
        self,
        factory: sessionmaker,
        client: ShopwareClient,
        config: ShopExportConfig,
        observer: RunObserver | None = None,
        *,
        job_id: int | None = None,
    ):
        self.factory = factory
        self.client = client
        self.config = config
        self.observer = observer or RunObserver()
        self.job_id = job_id
        self.counters: Counter[str] = Counter()
        self.failures: list[dict[str, str]] = []

    def snapshot(self) -> dict[str, Any]:
        data: dict[str, Any] = dict(self.counters)
        if self.failures:
            data["failures"] = self.failures[:SAMPLES]
        return data

    def run(self, options: ShopPriceOptions | None = None) -> ShopPriceResult:
        options = options or ShopPriceOptions()
        with transaction(self.factory) as session:
            settings, _ = pricing.load_settings(session)
            quotes = pricing.quote_all(session, settings, references=options.references or None)
            if options.limit:
                quotes = quotes[: int(options.limit)]
            pushed = {
                row.product_id: row.net_price
                for row in session.scalars(
                    select(ShopPrice).where(ShopPrice.product_id.in_([q.product_id for q in quotes]))
                )
            }
        self.counters["products_selected"] = len(quotes)
        priced = [q for q in quotes if q.price is not None]
        self.counters["products_without_price"] = len(quotes) - len(priced)
        for q in priced:
            self.counters[f"rule_{q.rule}"] += 1
        self.observer.progress(STEP, 0, len(priced))
        if not priced:
            return ShopPriceResult("succeeded", self.snapshot())

        currencies = self.client.search(
            "currency", {"filter": [{"type": "equals", "field": "isoCode", "value": "EUR"}]}
        )
        if not currencies:
            raise ShopExportError("shop_setup", "the shop has no EUR currency")
        currency_id = currencies[0]["id"]
        ids = {q.product_id: stable_id("product", q.reference) for q in priced}
        in_shop = self.client.existing_ids("product", ids.values())
        todo = []
        for q in priced:
            if ids[q.product_id] not in in_shop:
                self.counters["products_not_in_shop"] += 1
            elif not options.force and pushed.get(q.product_id) == q.price:
                self.counters["prices_unchanged"] += 1
            else:
                todo.append(q)
        done = len(priced) - len(todo)
        self.observer.progress(STEP, done, len(priced))
        tax = Decimal(str(self.config.tax_rate))
        last_error = None
        for i in range(0, len(todo), BATCH):
            self.observer.check_stop()
            batch = todo[i : i + BATCH]
            payload = [
                {
                    "id": ids[q.product_id],
                    "price": [
                        {
                            "currencyId": currency_id,
                            "net": float(q.price),
                            "gross": float(_gross(q.price, tax)),
                            "linked": True,
                        }
                    ],
                }
                for q in batch
            ]
            try:
                self.client.sync([{"entity": "product", "action": "upsert", "payload": payload}])
            except ShopwareAuthError:
                raise
            except ShopwareError as exc:
                self.counters["prices_failed"] += len(batch)
                last_error = str(exc)[:500]
                self.failures.append({"references": ", ".join(q.reference for q in batch[:5]), "error": last_error})
                log.warning("shop price update batch failed: %s", exc)
            else:
                self._record(batch, tax)
                self.counters["prices_updated"] += len(batch)
            done += len(batch)
            self.observer.checkpoint(self.snapshot(), 0)
            self.observer.progress(STEP, done, len(priced))

        if self.counters["prices_failed"] and not self.counters["prices_updated"]:
            return ShopPriceResult("failed", self.snapshot(), last_error)
        if self.counters["prices_failed"]:
            return ShopPriceResult("partial", self.snapshot(), last_error)
        return ShopPriceResult("succeeded", self.snapshot())

    def _record(self, batch: list[pricing.PriceQuote], tax: Decimal) -> None:
        now = datetime.now(UTC)
        rows = [
            {
                "product_id": q.product_id,
                "net_price": q.price,
                "gross_price": _gross(q.price, tax),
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
            for q in batch
        ]
        stmt = insert(ShopPrice).values(rows)
        stmt = stmt.on_conflict_do_update(
            index_elements=[ShopPrice.product_id],
            set_={c: stmt.excluded[c] for c in ("net_price", "gross_price", "rule", "details", "pushed_at", "job_id")},
        )
        with transaction(self.factory) as session:
            session.execute(stmt)


def _gross(net: Decimal, tax: Decimal) -> Decimal:
    return (net * (1 + tax / 100)).quantize(Decimal("0.0001"), rounding=ROUND_HALF_UP)

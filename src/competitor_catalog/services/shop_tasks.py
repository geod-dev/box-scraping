"""What the three shop tasks share (``shop_export``, ``shop_price_update``, ``shop_stock_update``):
whether they can run, the connection to the shop, and the tally of one run."""

from __future__ import annotations

from collections import Counter
from dataclasses import dataclass
from typing import Any

from competitor_catalog.core.config import CompetitorConfig
from competitor_catalog.db.models import Competitor, ShopListing
from competitor_catalog.shop.config import ShopConfig, sells_in_shop
from competitor_catalog.shop.model import ListingRef
from competitor_catalog.shop.shopify import ShopifyGateway
from competitor_catalog.shop.shopify_client import ShopifyClient, ShopifyCredentials

SAMPLES = 20  # failures kept in the job counters

REFUSALS = {
    "shop_export_unsupported": "this competitor is not sold in the shop (options.shop_export of its config)",
    "shop_export_not_configured": (
        "the shop is not configured (SHOPIFY_STORE, and SHOPIFY_ACCESS_TOKEN or SHOPIFY_CLIENT_ID +"
        " SHOPIFY_CLIENT_SECRET)"
    ),
}


class ShopTaskError(Exception):
    """The task cannot run; ``code`` is a stable refusal code."""

    def __init__(self, code: str, message: str):
        super().__init__(message)
        self.code = code
        self.message = message


def refusal(competitor: Competitor | CompetitorConfig) -> str | None:
    if not sells_in_shop(competitor):
        return "shop_export_unsupported"
    if ShopifyCredentials.from_env() is None:
        return "shop_export_not_configured"
    return None


def connect(config: ShopConfig) -> ShopifyGateway:
    credentials = ShopifyCredentials.from_env()
    if credentials is None:
        raise ShopTaskError("shop_export_not_configured", REFUSALS["shop_export_not_configured"])
    client = ShopifyClient(credentials, timeout_seconds=config.timeout_seconds, max_attempts=config.max_attempts)
    return ShopifyGateway(client)


def listing_ref(row: ShopListing) -> ListingRef:
    return ListingRef(row.shop_product_id, row.shop_variant_id, row.shop_inventory_item_id)


@dataclass
class ShopTaskResult:
    status: str  # succeeded, partial or failed
    counters: dict[str, Any]
    error: str | None = None


class Tally:
    """Counters and failure samples of one run."""

    def __init__(self) -> None:
        self.counters: Counter[str] = Counter()
        self.failures: list[dict[str, str]] = []
        self.last_error: str | None = None

    def fail(self, counter: str, subject: str, message: str) -> None:
        self.counters[counter] += 1
        self.last_error = f"{subject}: {message}"
        if len(self.failures) < SAMPLES:
            self.failures.append({"reference": subject, "error": message[:500]})

    def snapshot(self, **extra: Any) -> dict[str, Any]:
        data: dict[str, Any] = dict(self.counters)
        if self.failures:
            data["failures"] = list(self.failures)
        data.update({k: v for k, v in extra.items() if v})
        return data

    def result(
        self, *, done: int, failed: int, incomplete: bool = False, error: str | None = None, **extra: Any
    ) -> ShopTaskResult:
        """Failed when nothing was done but something failed; partial when some failed or the
        selection could not be completed."""
        if failed and not done:
            status = "failed"
        elif failed or incomplete:
            status = "partial"
        else:
            status = "succeeded"
        return ShopTaskResult(status, self.snapshot(**extra), error or self.last_error)

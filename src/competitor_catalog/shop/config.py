"""``options.shop_export`` of a competitor config: the competitor whose products the shop sells."""

from __future__ import annotations

from dataclasses import dataclass, fields
from typing import Any

from competitor_catalog.core.config import CompetitorConfig
from competitor_catalog.db.models import Competitor


@dataclass(frozen=True)
class ShopConfig:
    enabled: bool = False
    category_skip_levels: int = 0  # top levels of the category path that get no collection
    sku_prefix: str = ""  # shop SKU = prefix + catalog reference
    in_stock_quantity: int = 1000  # stock of a product the supplier confirms without a quantity
    upload_documents: bool = True  # technical sheets (PDF) hosted by the shop, linked from the description
    timeout_seconds: float = 60.0
    max_attempts: int = 4

    @classmethod
    def from_options(cls, options: dict[str, Any] | None) -> ShopConfig:
        raw = (options or {}).get("shop_export") or {}
        if not isinstance(raw, dict):
            raise ValueError("options.shop_export must be a mapping")
        known = {f.name for f in fields(cls)}
        unknown = sorted(set(raw) - known)
        if unknown:
            raise ValueError(f"unknown options.shop_export keys: {unknown}")
        config = cls(**raw)
        if config.category_skip_levels < 0:
            raise ValueError("options.shop_export.category_skip_levels must be >= 0")
        if config.in_stock_quantity < 0:
            raise ValueError("options.shop_export.in_stock_quantity must be >= 0")
        return config


def shop_config(competitor: Competitor | CompetitorConfig) -> ShopConfig:
    """The competitor's shop options; an invalid block disables the shop tasks."""
    if isinstance(competitor, CompetitorConfig):
        options = competitor.options
    else:
        options = (competitor.config or {}).get("options")
    try:
        return ShopConfig.from_options(options)
    except (TypeError, ValueError):
        return ShopConfig()


def sells_in_shop(competitor: Competitor | CompetitorConfig) -> bool:
    return shop_config(competitor).enabled

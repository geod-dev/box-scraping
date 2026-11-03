"""carton.fr price tiers of one variant, normalised to ONE piece (``price_basis=unit``, ``price_unit_quantity=1``).

Rules, from the site's own pricing script (``js_produit.js``, the only evidence without a cart):

* every price is HT (the header says ``Prix unitaire (€ HT)``; the TTC shown on the site is HT x 1.2);
* a customer orders multiples of the order step ``nbc`` (``data-nbparconditionnement``); the script prices a
  quantity with the first breakpoint whose ``ma`` is >= quantity. A breakpoint with ``ma < nbc`` can never apply and
  is dropped from the observations (kept in ``metadata.site_tiers``);
* a table headed ``Prix du pack`` / ``Prix de la boite`` prices one pack of ``sold`` pieces: the unit price is the
  pack price divided by ``sold`` (pack-of-100 bags, boxes of 1 000 pouches);
* a row without ``data-tarifs`` (one row of the site) is rebuilt from its visible prices and tier headers.
"""

from __future__ import annotations

import re
from decimal import Decimal

from competitor_catalog.adapters.carton.product_page import Row
from competitor_catalog.core.errors import PageParseError
from competitor_catalog.core.normalize import fold
from competitor_catalog.core.types import PriceBasis, PriceSnapshot, PriceTier, TaxMode

UNIT = "unité"
OPEN_ENDED = 999999  # "ma" of the last breakpoint
PER_PACK_HEADERS = ("prix du pack", "prix de la boite")


def price_snapshot(row: Row, currency: str) -> PriceSnapshot:
    breakpoints, warnings = _breakpoints(row)
    nbc = row.nbc or row.sold or 1
    per_pack = fold(row.price_header).startswith(PER_PACK_HEADERS)
    pieces = row.sold if per_pack and row.sold and row.sold > 1 else 1  # pieces per site unit
    tiers: list[PriceTier] = []
    dropped = 0
    for mi, ma, mo in breakpoints:
        if ma < nbc:
            dropped += 1
            continue
        high = None if ma >= OPEN_ENDED else ma + 1  # site bounds are inclusive, PriceTier's max is exclusive
        tiers.append(
            PriceTier(
                price=mo / pieces,
                currency=currency,
                price_basis=PriceBasis.UNIT,
                tax_mode=TaxMode.EXCL_TAX,
                min_quantity=Decimal(max(mi, nbc) * pieces),
                max_quantity=None if high is None else Decimal(high * pieces),
                max_inclusive=False,
                quantity_unit=UNIT,
                price_unit=UNIT,
                price_unit_quantity=Decimal(1),
                is_promotional=False,
                metadata={"site_min": mi, "site_max": ma, "site_price": str(mo)},
            )
        )
    if dropped:
        warnings.append(f"{dropped} tier(s) below the minimum order quantity {nbc} ignored (site JS pricing rule)")
    if not tiers:
        raise PageParseError(f"{row.ref}: no usable price tier")
    metadata = {
        "availability": "unavailable" if row.unavailable else "in_stock",
        "site_price_unit": "pack" if pieces > 1 else "piece",
        "pieces_per_site_unit": pieces,
        "order_step": nbc,
        "min_order_quantity": nbc * pieces,
        "site_tiers": [{"mi": mi, "ma": ma, "mo": str(mo)} for mi, ma, mo in breakpoints],
        "price_header": row.price_header,
    }
    return PriceSnapshot(tiers=tiers, price_found=True, metadata=metadata, warnings=warnings)


def _breakpoints(row: Row) -> tuple[list[tuple[int, int, Decimal]], list[str]]:
    """(mi, ma, mo) per breakpoint, from data-tarifs or, without it, from the displayed prices and headers."""
    if row.tarifs is not None:
        return row.tarifs, []
    starts: list[int] = []
    for label in row.tier_labels:
        number = re.search(r"\d+", label)
        if number is None:
            raise PageParseError(f"{row.ref}: no data-tarifs and no tier header")
        starts.append(0 if label.lstrip().startswith("-") else int(number.group()))
    prices = [price for price in row.visible if price is not None]
    if not starts or len(starts) != len(row.visible) or len(prices) != len(starts):
        raise PageParseError(f"{row.ref}: no data-tarifs and unusable displayed prices")
    if any(after <= before for before, after in zip(starts, starts[1:], strict=False)):
        raise PageParseError(f"{row.ref}: no data-tarifs and unordered tier headers")
    ends = [*starts[1:], None]
    breakpoints = [
        (mi, OPEN_ENDED if end is None else end - 1, price) for mi, end, price in zip(starts, ends, prices, strict=True)
    ]
    return breakpoints, ["no data-tarifs on the row: tiers rebuilt from the visible prices and labels"]

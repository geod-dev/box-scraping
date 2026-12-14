"""A scraped reference product turned into a shop :class:`~.model.Listing` (pure, no I/O)."""

from __future__ import annotations

import html
import re
from collections.abc import Sequence
from dataclasses import dataclass
from decimal import ROUND_HALF_UP, Decimal, InvalidOperation
from pathlib import PurePosixPath
from typing import Any
from urllib.parse import urlparse

from competitor_catalog.core.normalize import slug_key
from competitor_catalog.db.models import Product
from competitor_catalog.shop.config import ShopConfig
from competitor_catalog.shop.model import Collection, Document, Image, Listing, Price

CHARACTERISTIC_SOURCES = ("characteristics", "technical_information")
NO_BRAND = {"", "sans marque", "sans-marque", "no brand"}
MAX_TEXT = 255
MAX_HANDLE = 255


@dataclass(frozen=True)
class CategoryNode:
    url: str
    name: str


def plain(text: str | None) -> str:
    return re.sub(r"\s+", " ", text or "").strip()


def handle(text: str) -> str:
    """URL key: lowercase ASCII words joined by hyphens."""
    return slug_key(text).replace("_", "-").strip("-")


def weight_kg(text: str | None) -> float | None:
    """``"(201 g )"`` -> 0.201, ``"1,5 kg"`` -> 1.5."""
    match = re.search(r"(\d+(?:[.,]\d+)?)\s*(kg|g)\b", text or "", re.IGNORECASE)
    if not match:
        return None
    value = float(match.group(1).replace(",", "."))
    return round(value / 1000 if match.group(2).lower() == "g" else value, 4)


def placeholder_price(observations: Sequence[dict[str, Any]], vat_rate: Decimal) -> Decimal | None:
    """Price excl. VAT of one sales unit, from the latest scraped prices (lowest quantity tier first)."""
    for row in observations:
        if row.get("price") is None:
            continue
        per = Decimal(str(row.get("price_unit_quantity") or 1)) or Decimal(1)
        net = Decimal(str(row["price"])) / per
        if row.get("tax_mode") == "incl_tax":
            net = net / (1 + vat_rate / 100)
        return net.quantize(Decimal("0.0001"), rounding=ROUND_HALF_UP)
    return None


def characteristics_of(product: Product) -> tuple[tuple[str, str], ...]:
    """(label, value) of every characteristic with a value, in page order, without duplicates."""
    seen: set[tuple[str, str]] = set()
    result = []
    for attr in product.attributes or []:
        if not isinstance(attr, dict) or attr.get("empty") or attr.get("source") not in CHARACTERISTIC_SOURCES:
            continue
        label = plain(attr.get("label") or attr.get("name"))
        numeric = attr.get("numeric_value")
        value = _number_text(numeric) if numeric is not None else plain(str(attr.get("value") or ""))
        key = (label.lower(), value.lower())
        if label and value and len(label) <= MAX_TEXT and len(value) <= MAX_TEXT and key not in seen:
            seen.add(key)
            result.append((label, value))
    return tuple(result)


def collections_of(path: Sequence[CategoryNode], skip_levels: int) -> tuple[Collection, ...]:
    """One collection per category of the path below the skipped levels. The handle is made of
    the names from the first kept level: two categories with the same name in different branches
    stay apart."""
    kept = list(path)[skip_levels:]
    return tuple(
        Collection(handle=handle(" ".join(n.name for n in kept[: i + 1]))[:MAX_HANDLE], title=node.name)
        for i, node in enumerate(kept)
    )


def build_listing(
    product: Product,
    path: Sequence[CategoryNode],
    observations: Sequence[dict[str, Any]],
    config: ShopConfig,
    *,
    vat_percent: Decimal,
) -> Listing:
    reference = str(product.catalog_reference).strip()
    extra = product.extra or {}
    title = plain(product.title) or reference
    unit = extra.get("price_unit") if isinstance(extra.get("price_unit"), dict) else {}
    brand = plain(product.brand)
    collections = collections_of(path, config.category_skip_levels)
    return Listing(
        reference=reference,
        sku=f"{config.sku_prefix}{reference}",
        title=title[:MAX_TEXT],
        summary=plain(product.description),
        paragraphs=tuple(p for p in (plain(line) for line in (product.long_description or "").splitlines()) if p),
        characteristics=characteristics_of(product),
        vendor=brand if brand.lower() not in NO_BRAND else None,
        product_type=collections[-1].title if collections else None,
        collections=collections,
        images=_images(product, title),
        documents=_documents(extra) if config.upload_documents else (),
        weight_kg=weight_kg(extra.get("weight_text")),
        sales_unit=re.sub(r"\(s\)$", "", plain(unit.get("desc"))).strip() or None,
        min_quantity=_count(unit.get("minOrderQty")) or 1,
        quantity_step=_count(unit.get("step")) or 1,
        source_url=product.url,
        placeholder_price=_with_vat(placeholder_price(observations, vat_percent), vat_percent),
    )


def description_html(listing: Listing, documents: Sequence[tuple[str, str]] = ()) -> str:
    """Summary, long description, characteristics table, then the links to the hosted
    documents ``(url, title)``. Every text is escaped."""
    esc = html.escape
    parts = []
    if listing.summary:
        parts.append(f"<p><strong>{esc(listing.summary)}</strong></p>")
    parts.extend(f"<p>{esc(p)}</p>" for p in listing.paragraphs)
    if listing.characteristics:
        rows = "".join(
            f"<tr><th>{esc(label)}</th><td>{esc(value)}</td></tr>" for label, value in listing.characteristics
        )
        parts.append(f"<h3>Caractéristiques</h3><table>{rows}</table>")
    if documents:
        links = "".join(
            f'<li><a href="{esc(url, quote=True)}" target="_blank" rel="noopener">{esc(text)}</a></li>'
            for url, text in documents
        )
        parts.append(f"<h3>Documentation</h3><ul>{links}</ul>")
    return "\n".join(parts)


def _with_vat(net: Decimal | None, vat_percent: Decimal) -> Price | None:
    if net is None:
        return None
    return Price(net, (net * (1 + vat_percent / 100)).quantize(Decimal("0.0001"), rounding=ROUND_HALF_UP))


def _images(product: Product, title: str) -> tuple[Image, ...]:
    rows = [im for im in product.images or [] if isinstance(im, dict) and im.get("url")]
    rows.sort(key=lambda im: im.get("position") or 0)
    return tuple(Image(url=str(im["url"]), alt=plain(im.get("alt")) or title) for im in rows)


def _documents(extra: dict[str, Any]) -> tuple[Document, ...]:
    result = []
    for doc in extra.get("documents") or []:
        if isinstance(doc, dict) and doc.get("url") and _is_pdf(str(doc["url"])):
            result.append(Document(url=str(doc["url"]), title=plain(doc.get("title")) or "Fiche technique"))
    return tuple(result)


def _is_pdf(url: str) -> bool:
    return PurePosixPath(urlparse(url).path).suffix.lower() == ".pdf"


def _number_text(value: Any) -> str:
    """French writing of a number: ``1.5`` -> ``"1,5"``, ``1280.0`` -> ``"1280"``."""
    try:
        number = Decimal(str(value))
    except (InvalidOperation, ValueError):
        return str(value)
    return f"{number.normalize():f}".replace(".", ",")


def _count(value: Any) -> int | None:
    """A whole quantity >= 1, else None (``10.0`` -> 10, ``0.5`` -> None)."""
    try:
        number = Decimal(str(value))
    except (InvalidOperation, ValueError, TypeError):
        return None
    return int(number) if number >= 1 and number == number.to_integral_value() else None

"""Operation D: export scraped Antalis products to the shop (Shopware 6, ``shop/``).

For each selected product (a list of Antalis references, a category, or both) everything the
scraper knows goes to Shopware: title, short and long description, images (Shopware downloads
them from the Antalis URLs), technical sheets (PDF, linked from the description), every
characteristic as a Shopware *property* (product page table and category filters), brand,
weight, dimensions, minimum quantity and quantity step of the sales unit, delivery time, and
the Antalis category path as shop categories.

Records get ids derived from the Antalis data (:func:`competitor_catalog.shopware.stable_id`),
so exporting a product again updates it in place. What the export owns is rewritten on every
export (texts, images, properties, categories of the product); categories, properties and
brands that already exist in the shop are only linked, never renamed (edit them freely in the
admin). The price and the active flag belong to the shop once the product exists: a new product
gets the Antalis e-shop price as a placeholder and stays inactive, unless the options say otherwise.

Configured per competitor in ``options.shop_export``; the shop and its credentials come from the
environment (``SHOPWARE_URL``, ``SHOPWARE_CLIENT_ID``, ``SHOPWARE_CLIENT_SECRET``).
"""

from __future__ import annotations

import html
import logging
import re
from collections import Counter
from dataclasses import dataclass, field
from datetime import UTC, datetime
from decimal import ROUND_HALF_UP, Decimal, InvalidOperation
from pathlib import PurePosixPath
from typing import Any
from urllib.parse import urlparse

from sqlalchemy import Select, func, select
from sqlalchemy.orm import Session, sessionmaker

from competitor_catalog.core.config import CompetitorConfig
from competitor_catalog.core.normalize import slug_key
from competitor_catalog.db import repositories as repo
from competitor_catalog.db.models import Category, Competitor, Product
from competitor_catalog.db.session import transaction
from competitor_catalog.services.runs import RunObserver
from competitor_catalog.shopware import (
    ShopwareAuthError,
    ShopwareClient,
    ShopwareCredentials,
    ShopwareError,
    stable_id,
)

log = logging.getLogger(__name__)

STEP = "export_products"
STOREFRONT_TYPE_ID = "8a243080f92e4c719546314b577cf82b"  # Shopware Defaults::SALES_CHANNEL_TYPE_STOREFRONT
VISIBILITY_ALL = 30
MAX_CONSECUTIVE_FAILURES = 5
PROPERTY_SOURCES = ("characteristics", "technical_information")
NO_BRAND = {"", "sans marque", "sans-marque", "no brand"}
FRENCH_VAT_RATES = (Decimal("20"), Decimal("10"), Decimal("5.5"), Decimal("2.1"))
CUSTOM_FIELD_SET = "antalis"
MAX_LINE_QUANTITY = 100_000  # maximum quantity of one cart line (core.cart.maxQuantity)
SAMPLES = 20  # failures / unknown references kept in the job counters


class ShopExportError(Exception):
    """The export cannot run; ``code`` is a stable refusal code."""

    def __init__(self, code: str, message: str):
        super().__init__(message)
        self.code = code
        self.message = message


@dataclass(frozen=True)
class ShopExportConfig:
    """``options.shop_export`` of a competitor config."""

    enabled: bool = False
    category_skip_levels: int = 0  # top levels of the competitor category path not created in the shop
    tax_rate: float = 20.0  # VAT of the exported products (created in the shop if missing)
    product_number_prefix: str = ""  # shop product number = prefix + catalog reference
    upload_documents: bool = True  # technical sheets (PDF) as shop media, linked from the description
    timeout_seconds: float = 120.0
    max_attempts: int = 3

    @classmethod
    def from_options(cls, options: dict[str, Any] | None) -> ShopExportConfig:
        raw = (options or {}).get("shop_export") or {}
        if not isinstance(raw, dict):
            return cls()
        allowed = set(cls.__dataclass_fields__)
        config = cls(**{k: v for k, v in raw.items() if k in allowed})
        if int(config.category_skip_levels) < 0:
            raise ValueError("shop_export.category_skip_levels must be >= 0")
        return config


def export_config(competitor: Competitor | CompetitorConfig) -> ShopExportConfig:
    options = (
        competitor.options if isinstance(competitor, CompetitorConfig) else (competitor.config or {}).get("options")
    )
    try:
        return ShopExportConfig.from_options(options)
    except (TypeError, ValueError):
        return ShopExportConfig()


def supports_shop_export(competitor: Competitor | CompetitorConfig) -> bool:
    return export_config(competitor).enabled


REFUSALS = {
    "shop_export_unsupported": "this competitor is not exported to the shop (options.shop_export of its config)",
    "shop_export_not_configured": (
        "the shop is not configured (SHOPWARE_URL, and SHOPWARE_CLIENT_ID + SHOPWARE_CLIENT_SECRET"
        " or SHOPWARE_ADMIN_USER + SHOPWARE_ADMIN_PASSWORD)"
    ),
}


def refusal(competitor: Competitor) -> str | None:
    if not supports_shop_export(competitor):
        return "shop_export_unsupported"
    if ShopwareCredentials.from_env() is None:
        return "shop_export_not_configured"
    return None


def make_client(config: ShopExportConfig) -> ShopwareClient:
    credentials = ShopwareCredentials.from_env()
    if credentials is None:
        raise ShopExportError("shop_export_not_configured", REFUSALS["shop_export_not_configured"])
    return ShopwareClient(credentials, timeout_seconds=config.timeout_seconds, max_attempts=config.max_attempts)


@dataclass
class ShopExportOptions:
    references: list[str] = field(default_factory=list)  # catalog references (Antalis product numbers)
    category: str | None = None  # category id, external id or URL: the whole subtree
    limit: int | None = None
    include_missing: bool = False  # also products no longer seen on the site
    activate: bool = False  # make the exported products visible and buyable (new ones are inactive otherwise)
    update_prices: bool = False  # also overwrite the price of products already in the shop

    def __post_init__(self) -> None:
        self.references = [str(r).strip() for r in self.references if str(r).strip()]


@dataclass
class ShopExportResult:
    status: str
    counters: dict[str, Any]
    product_ids: list[int]
    error: str | None = None


def select_products_stmt(session: Session, competitor_id: int, options: ShopExportOptions) -> Select[tuple[Product]]:
    stmt = select(Product).where(Product.competitor_id == competitor_id, Product.catalog_reference.is_not(None))
    if not options.include_missing:
        stmt = stmt.where(Product.status == "active")
    if options.category:
        category = repo.find_category_by_any(session, competitor_id, str(options.category))
        if category is None:
            raise ShopExportError("invalid_options", f"unknown category {options.category!r}")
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
    except ShopExportError:
        return 0
    return session.scalar(select(func.count()).select_from(stmt.subquery())) or 0


# --------------------------------------------------------------------------- shop setup


@dataclass
class ShopContext:
    """What the export needs from the shop, resolved once per run by :func:`ensure_shop_setup`."""

    currency_id: str
    tax_id: str
    tax_rate: Decimal
    sales_channel_id: str
    navigation_category_id: str
    product_media_folder_id: str | None
    delivery_time_1_2_days_id: str
    changes: list[str] = field(default_factory=list)


def tax_id_for(rate: Decimal) -> str:
    return stable_id("tax", f"{rate.normalize():f}")


def _vat_name(rate: Decimal) -> str:
    return f"TVA {rate.normalize():f}".replace(".", ",") + " %"


def ensure_shop_setup(client: ShopwareClient, config: ShopExportConfig) -> ShopContext:
    """Idempotent: French VAT rates, French texts on the storefront, the Antalis custom fields and
    the delivery time the export uses. Returns the ids the export needs."""
    changes: list[str] = []
    currencies = client.search("currency", {"filter": [{"type": "equals", "field": "isoCode", "value": "EUR"}]})
    if not currencies:
        raise ShopExportError("shop_setup", "the shop has no EUR currency")
    channels = client.search(
        "sales_channel",
        {
            "filter": [{"type": "equals", "field": "typeId", "value": STOREFRONT_TYPE_ID}],
            "associations": {"domains": {}},
        },
    )
    if not channels:
        raise ShopExportError("shop_setup", "the shop has no storefront sales channel")
    channel = channels[0]

    # VAT: the installer only creates the German rates (19 %, 7 %).
    rate = Decimal(str(config.tax_rate))
    rates = sorted({*FRENCH_VAT_RATES, rate}, reverse=True)
    existing_taxes = client.existing_ids("tax", [tax_id_for(r) for r in rates])
    missing_taxes = [
        {"id": tax_id_for(r), "name": _vat_name(r), "taxRate": float(r), "position": i + 1}
        for i, r in enumerate(rates)
        if tax_id_for(r) not in existing_taxes
    ]
    if missing_taxes:
        changes.append("VAT rates " + ", ".join(t["name"] for t in missing_taxes))

    # Storefront texts in French: the installer leaves the domains on the English snippet set.
    domain_updates = []
    sets = client.search("snippet_set", {"filter": [{"type": "equals", "field": "iso", "value": "fr-FR"}]})
    if sets:
        for domain in channel.get("domains") or []:
            if domain.get("languageId") == channel.get("languageId") and domain.get("snippetSetId") != sets[0]["id"]:
                domain_updates.append({"id": domain["id"], "snippetSetId": sets[0]["id"]})
                changes.append(f"French storefront texts on {domain.get('url')}")

    delivery_id = stable_id("delivery-time", "1-2-days")
    custom_set_id = stable_id("custom-field-set", CUSTOM_FIELD_SET)
    known = client.existing_ids("delivery_time", [delivery_id]) | client.existing_ids(
        "custom_field_set", [custom_set_id]
    )
    delivery = (
        []
        if delivery_id in known
        else [{"id": delivery_id, "name": "1 à 2 jours ouvrés", "min": 1, "max": 2, "unit": "day"}]
    )
    custom_sets = [] if custom_set_id in known else [_custom_field_set(custom_set_id)]
    if delivery:
        changes.append("delivery time 1-2 days")
    if custom_sets:
        changes.append("custom fields Antalis")

    client.sync(
        [
            {"entity": "tax", "action": "upsert", "payload": missing_taxes},
            {"entity": "sales_channel_domain", "action": "upsert", "payload": domain_updates},
            {"entity": "delivery_time", "action": "upsert", "payload": delivery},
            {"entity": "custom_field_set", "action": "upsert", "payload": custom_sets},
        ]
    )
    folders = client.search(
        "media_default_folder",
        {"filter": [{"type": "equals", "field": "entity", "value": "product"}], "associations": {"folder": {}}},
    )
    folder_id = (folders[0].get("folder") or {}).get("id") if folders else None

    # Shopware caps every cart line at 100 units by default: far too low for packaging (pallets).
    current_max = (client.request("GET", "/api/_action/system-config", params={"domain": "core.cart"}) or {}).get(
        "core.cart.maxQuantity"
    )
    if not isinstance(current_max, int) or current_max < MAX_LINE_QUANTITY:
        client.request(
            "POST", "/api/_action/system-config/batch", json={"null": {"core.cart.maxQuantity": MAX_LINE_QUANTITY}}
        )
        changes.append(f"maximum quantity per cart line {current_max or 100} -> {MAX_LINE_QUANTITY}")
    return ShopContext(
        currency_id=currencies[0]["id"],
        tax_id=tax_id_for(rate),
        tax_rate=rate,
        sales_channel_id=channel["id"],
        navigation_category_id=channel["navigationCategoryId"],
        product_media_folder_id=folder_id,
        delivery_time_1_2_days_id=delivery_id,
        changes=changes,
    )


def _custom_field_set(set_id: str) -> dict[str, Any]:
    def field_(name: str, label: str, type_: str, position: int) -> dict[str, Any]:
        component = "sw-datepicker" if type_ == "datetime" else "sw-field"
        return {
            "id": stable_id("custom-field", name),
            "name": name,
            "type": type_,
            "config": {
                "label": {"fr-FR": label, "en-GB": label},
                "componentName": component,
                "customFieldType": type_,
                "customFieldPosition": position,
                **({"type": "datetime", "dateType": "datetime"} if type_ == "datetime" else {"type": "text"}),
            },
        }

    return {
        "id": set_id,
        "name": CUSTOM_FIELD_SET,
        "config": {"label": {"fr-FR": "Antalis", "en-GB": "Antalis"}},
        "relations": [
            {"id": stable_id("custom-field-set-relation", CUSTOM_FIELD_SET, "product"), "entityName": "product"}
        ],
        "customFields": [
            field_("antalis_reference", "Référence Antalis", "text", 1),
            field_("antalis_url", "Page Antalis", "text", 2),
            field_("antalis_exported_at", "Dernier export depuis le scraper", "datetime", 3),
        ],
    }


# --------------------------------------------------------------------------- mapping (pure)


@dataclass(frozen=True)
class CategoryNode:
    url: str
    name: str


@dataclass(frozen=True)
class MediaFile:
    media_id: str
    url: str
    file_name: str
    extension: str
    alt: str | None = None
    title: str | None = None


@dataclass
class ProductExport:
    """Everything one product writes to the shop (built from the database, no API call)."""

    product_id: str
    reference: str
    product: dict[str, Any]  # product upsert payload (without media links, added once uploaded)
    categories: list[dict[str, Any]]  # created only if missing
    property_groups: list[dict[str, Any]]
    property_options: list[dict[str, Any]]
    manufacturer: dict[str, Any] | None
    images: list[MediaFile]
    documents: list[tuple[MediaFile, str]]  # (file, link text)
    placeholder_price: Decimal | None
    short_description: str | None = None
    long_description: str | None = None


def _plain(text: str | None) -> str:
    return re.sub(r"\s+", " ", text or "").strip()


def _number_text(value: Any) -> str:
    try:
        d = Decimal(str(value))
    except (InvalidOperation, ValueError):
        return str(value)
    text = f"{d.normalize():f}"
    return text.replace(".", ",")


def weight_kg(text: str | None) -> float | None:
    """``"(201 g )"`` -> 0.201, ``"1,5 kg"`` -> 1.5."""
    match = re.search(r"(\d+(?:[.,]\d+)?)\s*(kg|g)\b", text or "", re.IGNORECASE)
    if not match:
        return None
    value = float(match.group(1).replace(",", "."))
    return round(value / 1000 if match.group(2).lower() == "g" else value, 4)


def _positive_int(value: Any) -> int | None:
    try:
        d = Decimal(str(value))
    except (InvalidOperation, ValueError, TypeError):
        return None
    return int(d) if d >= 1 and d == d.to_integral_value() else None


def _extension(url: str, default: str) -> str:
    suffix = PurePosixPath(urlparse(url).path).suffix.lower().lstrip(".")
    return suffix if suffix in {"jpg", "jpeg", "png", "webp", "gif", "pdf"} else default


def properties_of(product: Product) -> list[tuple[str, str]]:
    """(group label, value) of every characteristic with a value, in page order, without duplicates."""
    seen: set[tuple[str, str]] = set()
    result = []
    for attr in product.attributes or []:
        if not isinstance(attr, dict) or attr.get("empty") or attr.get("source") not in PROPERTY_SOURCES:
            continue
        label = _plain(attr.get("label") or attr.get("name"))
        raw = attr.get("numeric_value") if attr.get("numeric_value") is not None else attr.get("value")
        value = _number_text(raw) if attr.get("numeric_value") is not None else _plain(str(raw or ""))
        if not label or not value or len(label) > 255 or len(value) > 255:
            continue
        key = (label.lower(), value.lower())
        if key not in seen:
            seen.add(key)
            result.append((label, value))
    return result


def placeholder_price(observations: list[dict[str, Any]], vat_rate: Decimal) -> Decimal | None:
    """Net price of one sold unit from the latest scraped prices (lowest quantity tier)."""
    for row in observations:
        price = row.get("price")
        if price is None:
            continue
        price = Decimal(str(price))
        per = Decimal(str(row.get("price_unit_quantity") or 1)) or Decimal(1)
        net = price / per
        if row.get("tax_mode") == "incl_tax":
            net = net / (1 + vat_rate / 100)
        return net.quantize(Decimal("0.0001"), rounding=ROUND_HALF_UP)
    return None


def description_html(short: str | None, long: str | None, documents: list[tuple[str, str]]) -> str:
    """Short description, long description paragraphs, then the technical sheet links (url, text)."""
    parts = []
    short = _plain(short)
    if short:
        parts.append(f"<p><strong>{html.escape(short)}</strong></p>")
    for paragraph in re.split(r"\n\s*\n|\n", long or ""):
        paragraph = _plain(paragraph)
        if paragraph:
            parts.append(f"<p>{html.escape(paragraph)}</p>")
    if documents:
        links = "".join(
            f'<li><a href="{html.escape(url, quote=True)}" target="_blank" rel="noopener">{html.escape(title)}</a></li>'
            for url, title in documents
        )
        parts.append(f"<h3>Documentation</h3><ul>{links}</ul>")
    return "\n".join(parts)


def build_export(
    product: Product,
    category_path: list[CategoryNode],
    observations: list[dict[str, Any]],
    ctx: ShopContext,
    config: ShopExportConfig,
    *,
    exported_at: datetime,
) -> ProductExport:
    reference = str(product.catalog_reference).strip()
    pid = stable_id("product", reference)
    extra = product.extra or {}
    title = _plain(product.title) or reference

    # categories: the competitor path below the skipped levels, under the shop navigation root
    categories = []
    parent = ctx.navigation_category_id
    for node in category_path[int(config.category_skip_levels) :]:
        cid = stable_id("category", node.url)
        categories.append(
            {
                "id": cid,
                "parentId": parent,
                "name": node.name,
                "active": True,
                "visible": True,
                "type": "page",
                "displayNestedProducts": True,
            }
        )
        parent = cid

    groups: dict[str, dict[str, Any]] = {}
    options = []
    for label, value in properties_of(product):
        gid = stable_id("property-group", label.lower())
        groups.setdefault(
            gid,
            {
                "id": gid,
                "name": label,
                "displayType": "text",
                "sortingType": "alphanumeric",
                "filterable": True,
                "visibleOnProductDetailPage": True,
            },
        )
        options.append({"id": stable_id("property-option", gid, value.lower()), "groupId": gid, "name": value})

    brand = _plain(product.brand)
    manufacturer = None
    if brand.lower() not in NO_BRAND:
        manufacturer = {"id": stable_id("manufacturer", brand.lower()), "name": brand}

    slug = slug_key(title).replace("_", "-")[:60].strip("-") or reference
    images = []
    for i, image in enumerate(
        sorted(
            (im for im in product.images or [] if isinstance(im, dict) and im.get("url")),
            key=lambda im: im.get("position") or 0,
        )
    ):
        url = str(image["url"])
        images.append(
            MediaFile(
                media_id=stable_id("media", url),
                url=url,
                file_name=f"{slug}-{reference}-{i + 1}",
                extension=_extension(url, "jpg"),
                alt=_plain(image.get("alt")) or title,
                title=title,
            )
        )
    documents = []
    if config.upload_documents:
        for i, doc in enumerate(d for d in extra.get("documents") or [] if isinstance(d, dict) and d.get("url")):
            url = str(doc["url"])
            if _extension(url, "") != "pdf":
                continue
            text = _plain(doc.get("title")) or "Fiche technique"
            documents.append(
                (
                    MediaFile(stable_id("media", url), url, f"fiche-technique-{reference}-{i + 1}", "pdf", title=text),
                    text,
                )
            )

    norm = product.normalized_attributes or {}
    unit = extra.get("price_unit") if isinstance(extra.get("price_unit"), dict) else {}
    pack = re.sub(r"\(s\)$", "", _plain(unit.get("desc"))).strip()
    payload: dict[str, Any] = {
        "id": pid,
        "productNumber": f"{config.product_number_prefix}{reference}",
        "name": title[:255],
        "metaTitle": title[:255],
        "metaDescription": _plain(product.description)[:255] or None,
        "taxId": ctx.tax_id,
        "manufacturerId": manufacturer["id"] if manufacturer else None,
        "weight": weight_kg(extra.get("weight_text")),
        "length": norm.get("length_mm"),
        "width": norm.get("width_mm"),
        "height": norm.get("height_mm"),
        "minPurchase": _positive_int(unit.get("minOrderQty")) or 1,
        "purchaseSteps": _positive_int(unit.get("step")) or 1,
        "packUnit": pack or None,
        "packUnitPlural": (pack + "s" if pack and not pack.endswith(("s", "x")) else pack) or None,
        "deliveryTimeId": ctx.delivery_time_1_2_days_id if "24/48" in str(extra.get("availability") or "") else None,
        "categories": [{"id": categories[-1]["id"]}] if categories else [],
        "properties": [{"id": o["id"]} for o in options],
        "visibilities": [
            {
                "id": stable_id("visibility", pid, ctx.sales_channel_id),
                "salesChannelId": ctx.sales_channel_id,
                "visibility": VISIBILITY_ALL,
            }
        ],
        "customFields": {
            "antalis_reference": reference,
            "antalis_url": product.url,
            "antalis_exported_at": exported_at.isoformat(),
        },
    }
    return ProductExport(
        product_id=pid,
        reference=reference,
        product=payload,
        categories=categories,
        property_groups=list(groups.values()),
        property_options=options,
        manufacturer=manufacturer,
        images=images,
        documents=documents,
        placeholder_price=placeholder_price(observations, ctx.tax_rate),
        short_description=product.description,
        long_description=product.long_description,
    )


def price_payload(net: Decimal, ctx: ShopContext) -> list[dict[str, Any]]:
    gross = (net * (1 + ctx.tax_rate / 100)).quantize(Decimal("0.0001"), rounding=ROUND_HALF_UP)
    return [{"currencyId": ctx.currency_id, "net": float(net), "gross": float(gross), "linked": True}]


# --------------------------------------------------------------------------- run


class ShopExport:
    def __init__(
        self,
        factory: sessionmaker[Session],
        competitor_id: int,
        client: ShopwareClient,
        config: ShopExportConfig,
        observer: RunObserver | None = None,
    ):
        self.factory = factory
        self.competitor_id = competitor_id
        self.client = client
        self.config = config
        self.observer = observer or RunObserver()
        self.counters: Counter[str] = Counter()
        self.failures: list[dict[str, str]] = []
        self.not_found: list[str] = []
        self.setup_changes: list[str] = []
        self.last_error: str | None = None
        self._known: dict[str, set[str]] = {}  # entity -> ids known to exist in the shop

    def snapshot(self) -> dict[str, Any]:
        data: dict[str, Any] = dict(self.counters)
        if self.failures:
            data["failures"] = self.failures[:SAMPLES]
        if self.not_found:
            data["not_found_references"] = self.not_found[:SAMPLES]
        if self.setup_changes:
            data["shop_setup"] = self.setup_changes
        return data

    def run(self, options: ShopExportOptions | None = None) -> ShopExportResult:
        options = options or ShopExportOptions()
        with transaction(self.factory) as session:
            products = list(session.scalars(select_products_stmt(session, self.competitor_id, options)))
            paths = {p.id: self._category_path(session, p.category_id) for p in products}
            observations = {p.id: repo.latest_observations(session, p.id) for p in products}
            session.expunge_all()
        found = {str(p.catalog_reference).strip() for p in products}
        self.not_found = [r for r in dict.fromkeys(options.references) if r not in found]
        self.counters["products_selected"] = len(products)
        self.counters["references_not_found"] = len(self.not_found)
        self.observer.progress(STEP, 0, len(products))
        if not products:
            status = "partial" if self.not_found else "succeeded"
            return ShopExportResult(status, self.snapshot(), [], self._not_found_error())

        ctx = ensure_shop_setup(self.client, self.config)
        self.setup_changes = ctx.changes
        exported_at = datetime.now(UTC)
        existing = self.client.existing_ids("product", [stable_id("product", r) for r in found])
        consecutive = 0
        done = 0
        for product in products:
            self.observer.check_stop()
            export = build_export(
                product, paths[product.id], observations[product.id], ctx, self.config, exported_at=exported_at
            )
            try:
                self._export_one(export, ctx, options, is_new=export.product_id not in existing)
                consecutive = 0
            except ShopwareAuthError:
                raise
            except ShopwareError as exc:
                consecutive += 1
                self.counters["products_failed"] += 1
                self.last_error = f"{export.reference}: {exc}"
                self.failures.append({"reference": export.reference, "error": str(exc)[:500]})
                log.warning("shop export of %s failed: %s", export.reference, exc)
            done += 1
            self.observer.checkpoint(self.snapshot(), 0)
            self.observer.progress(STEP, done, len(products))
            if consecutive >= MAX_CONSECUTIVE_FAILURES:
                self.last_error = f"{consecutive} products failed in a row; last: {self.last_error}"
                break

        exported = self.counters["products_created"] + self.counters["products_updated"]
        if exported == 0 and self.counters["products_failed"]:
            status = "failed"
        elif self.counters["products_failed"] or self.not_found or done < len(products):
            status = "partial"
        else:
            status = "succeeded"
        return ShopExportResult(
            status, self.snapshot(), [p.id for p in products], self.last_error or self._not_found_error()
        )

    def _not_found_error(self) -> str | None:
        if not self.not_found:
            return None
        return f"{len(self.not_found)} reference(s) not in the scraped catalog: {', '.join(self.not_found[:10])}"

    @staticmethod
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

    # ------------------------------------------------------------------ one product
    def _missing(self, entity: str, records: list[dict[str, Any]]) -> list[dict[str, Any]]:
        """The records whose id does not exist in the shop yet (first sight asks the shop)."""
        known = self._known.setdefault(entity, set())
        unknown = [r["id"] for r in records if r["id"] not in known]
        if unknown:
            known.update(self.client.existing_ids(entity, unknown))
        missing = {r["id"]: r for r in records if r["id"] not in known}
        return list(missing.values())

    def _created(self, entity: str, records: list[dict[str, Any]]) -> None:
        self._known.setdefault(entity, set()).update(r["id"] for r in records)

    def _upload(self, files: list[MediaFile], ctx: ShopContext) -> dict[str, str | None]:
        """Creates and fills the media not in the shop yet; returns media id -> URL of those that have a file."""
        if not files:
            return {}
        ids = [f.media_id for f in files]
        present = {m["id"]: m for m in self.client.search("media", {"ids": ids, "limit": len(ids)})}
        new = [
            {"id": f.media_id, "mediaFolderId": ctx.product_media_folder_id, "alt": f.alt, "title": f.title}
            for f in files
            if f.media_id not in present
        ]
        self.client.sync([{"entity": "media", "action": "upsert", "payload": new}])
        urls: dict[str, str | None] = {}
        for f in files:
            current = present.get(f.media_id)
            if current and current.get("hasFile"):
                urls[f.media_id] = current.get("url")
                self.counters["media_reused"] += 1
                continue
            try:
                self.client.upload_media_from_url(f.media_id, f.url, file_name=f.file_name, extension=f.extension)
                self.counters["media_uploaded"] += 1
                urls[f.media_id] = None  # URL read below when needed
            except ShopwareAuthError:
                raise
            except ShopwareError as exc:
                self.counters["media_failed"] += 1
                log.warning("media %s could not be downloaded by the shop: %s", f.url, exc)
        return urls

    def _export_one(self, export: ProductExport, ctx: ShopContext, options: ShopExportOptions, *, is_new: bool) -> None:
        # 1. what the product links to (only created when missing: admin edits are kept)
        missing = {
            "category": self._missing("category", export.categories),
            "property_group": self._missing("property_group", export.property_groups),
            "property_group_option": self._missing("property_group_option", export.property_options),
            "product_manufacturer": self._missing(
                "product_manufacturer", [export.manufacturer] if export.manufacturer else []
            ),
        }
        self.client.sync([{"entity": e, "action": "upsert", "payload": p} for e, p in missing.items()])
        for entity, records in missing.items():
            self._created(entity, records)
        self.counters["categories_created"] += len(missing["category"])
        self.counters["properties_created"] += len(missing["property_group_option"])

        # 2. images and technical sheets (the shop downloads them)
        image_urls = self._upload(export.images, ctx)
        doc_files = [f for f, _ in export.documents]
        doc_urls = self._upload(doc_files, ctx)
        if any(url is None for url in doc_urls.values()):
            fresh = {m["id"]: m.get("url") for m in self.client.search("media", {"ids": list(doc_urls)})}
            doc_urls = {k: v or fresh.get(k) for k, v in doc_urls.items()}
        links = [(doc_urls[f.media_id], text) for f, text in export.documents if doc_urls.get(f.media_id)]
        self.counters["documents_linked"] += len(links)

        # 3. the product
        payload = dict(export.product)
        payload["description"] = description_html(export.short_description, export.long_description, links)
        media_links = [
            {"id": stable_id("product-media", export.product_id, f.media_id), "mediaId": f.media_id, "position": i}
            for i, f in enumerate(f for f in export.images if f.media_id in image_urls)
        ]
        payload["media"] = media_links
        payload["coverId"] = media_links[0]["id"] if media_links else None
        if is_new:
            payload["stock"] = 0
            payload["active"] = bool(options.activate)
        elif options.activate:
            payload["active"] = True
        if is_new or options.update_prices:
            net = export.placeholder_price if export.placeholder_price is not None else Decimal(0)
            payload["price"] = price_payload(net, ctx)
            if export.placeholder_price is None:
                self.counters["products_without_price"] += 1
                if payload.get("active"):  # never publish a product at 0 EUR
                    payload["active"] = False
                    self.counters["products_kept_inactive_without_price"] += 1

        deletes = [] if is_new else self._stale_links(export.product_id, payload)
        self.client.sync([{"entity": "product", "action": "upsert", "payload": [payload]}, *deletes])
        self.counters["products_created" if is_new else "products_updated"] += 1

    def _stale_links(self, product_id: str, payload: dict[str, Any]) -> list[dict[str, Any]]:
        """Deletes the categories, properties and images a previous export linked and this one does not."""
        current = self.client.search(
            "product",
            {"ids": [product_id], "associations": {"categories": {}, "properties": {}, "media": {}}},
        )
        if not current:
            return []
        row = current[0]
        keep_categories = {c["id"] for c in payload["categories"]}
        keep_options = {o["id"] for o in payload["properties"]}
        keep_media = {m["id"] for m in payload["media"]}
        return [
            {
                "entity": "product_category",
                "action": "delete",
                "payload": [
                    {"productId": product_id, "categoryId": c["id"]}
                    for c in row.get("categories") or []
                    if c["id"] not in keep_categories
                ],
            },
            {
                "entity": "product_property",
                "action": "delete",
                "payload": [
                    {"productId": product_id, "optionId": o["id"]}
                    for o in row.get("properties") or []
                    if o["id"] not in keep_options
                ],
            },
            {
                "entity": "product_media",
                "action": "delete",
                "payload": [{"id": m["id"]} for m in row.get("media") or [] if m["id"] not in keep_media],
            },
        ]

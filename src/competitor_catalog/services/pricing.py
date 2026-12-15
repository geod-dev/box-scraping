"""Selling prices of the shop, computed from the competitors' prices (Pricing page).

Only the Antalis products with a customer price answered by the pricing API (operation C) are
priced: the web prices cannot be ordered. For each of them, everything is brought to the price
excl. VAT of ONE sales unit of the Antalis product:

* **list price**: the latest Antalis web price (first tier), a reference only;
* **cost**: the Antalis customer price answered by the pricing API when it is for the same
  unit and plausible; without a usable cost the product gets no price (the margin limits cannot
  be kept);
* **competitor prices**: the latest first-tier price of every competitor product associated
  with it (validated matches, and auto matches when the rule says so). A price is left out,
  with its reason, when it is not per unit, in another currency, too old, from a competitor
  the rule ignores, or more than ``max_price_ratio`` times above/below the list price (the
  usual sign of another pack size).

Then: reference price (cheapest, median or average of the kept prices) + adjustment
(``adjust_percent``, e.g. -3 = 3 % below); no kept price: cost + ``fallback_margin_percent``.
The result never goes below cost + ``min_margin_percent`` (nor above cost +
``max_margin_percent`` or the list price when the rule says so), and is rounded to
``round_to``. Every quote says which rule decided it.

Mode ``formula`` replaces "reference price + adjustment" with a formula written by the user
(:mod:`competitor_catalog.services.pricing_formula`), e.g.
``if(offers > 0, max(cheapest * 0.97, cost * 1.10), cost * 1.25)``; the cost, the filters of
the competitor prices, the margin limits and the rounding still apply. A formula that gives no
price falls back to cost + ``fallback_margin_percent``.

The rule is stored in ``app_settings`` (key ``pricing``) and edited in the console; the
``shop_price_update`` task (:mod:`competitor_catalog.services.shop_prices`) pushes the prices.
"""

from __future__ import annotations

import statistics
from collections import defaultdict
from dataclasses import asdict, dataclass, field, fields
from datetime import UTC, datetime, timedelta
from decimal import ROUND_CEILING, ROUND_HALF_UP, Decimal, InvalidOperation
from typing import Any

from sqlalchemy import select, text
from sqlalchemy.orm import Session

from competitor_catalog.db.models import AppSetting, Competitor, Product, ProductMatch
from competitor_catalog.services import pricing_formula
from competitor_catalog.services.api_price_refresh import has_api_price
from competitor_catalog.shop.config import sells_in_shop

SETTINGS_KEY = "pricing"
REFERENCES = ("cheapest", "median", "average")
MODES = ("rule", "formula")
DEFAULT_FORMULA = "if(offers > 0, max(cheapest * 0.97, cost * 1.10), cost * 1.25)"
RULES = ("competitor", "formula", "min_margin", "max_margin", "list_cap", "fallback", "no_price")
RULE_LABELS = {
    "competitor": "Competitor price",
    "formula": "Formula",
    "min_margin": "Minimum margin",
    "max_margin": "Maximum margin",
    "list_cap": "Capped at the Antalis price",
    "fallback": "No competitor: cost + margin",
    "no_price": "No price",
}
API_COST_RANGE = (Decimal("0.2"), Decimal("1.5"))  # plausible API cost, relative to the list price
ZERO = Decimal(0)
HUNDRED = Decimal(100)


class PricingError(ValueError):
    pass


@dataclass
class PricingSettings:
    mode: str = "rule"  # rule (reference price + adjustment) | formula
    formula: str = DEFAULT_FORMULA  # used in mode formula
    reference: str = "cheapest"  # cheapest | median | average of the kept competitor prices
    adjust_percent: Decimal = Decimal("-3")  # applied to the reference price (-3 = 3 % below)
    competitors: list[str] = field(default_factory=list)  # competitor keys; empty = all
    include_auto_matched: bool = True  # False = validated matches only
    max_price_age_days: int = 60
    max_price_ratio: Decimal = Decimal("3")  # competitor price kept within list/ratio .. list*ratio
    unknown_tax_is_incl: bool = False  # competitor prices of unknown tax mode: incl. VAT?
    min_margin_percent: Decimal = Decimal("10")  # on cost
    max_margin_percent: Decimal | None = None  # on cost; None = no maximum
    fallback_margin_percent: Decimal = Decimal("25")  # on cost, when no competitor price is kept
    cap_at_list_price: bool = False  # never above the Antalis list price
    round_to: Decimal = Decimal("0.01")
    vat_percent: Decimal = Decimal("20")

    def __post_init__(self) -> None:
        for f in fields(self):
            value = getattr(self, f.name)
            if f.type in ("Decimal", "Decimal | None") and value is not None:
                try:
                    setattr(self, f.name, Decimal(str(value)))
                except InvalidOperation:
                    raise PricingError(f"{f.name}: not a number") from None
        if self.mode not in MODES:
            raise PricingError(f"mode must be one of {list(MODES)}")
        self.formula = str(self.formula or "").strip()
        if self.mode == "formula":
            try:
                pricing_formula.compile_formula(self.formula)
            except pricing_formula.FormulaError as exc:
                raise PricingError(f"formula: {exc}") from None
        if self.reference not in REFERENCES:
            raise PricingError(f"reference must be one of {list(REFERENCES)}")
        self.competitors = sorted({str(c) for c in self.competitors if str(c).strip()})
        self.max_price_age_days = int(self.max_price_age_days)
        if self.max_price_age_days < 1:
            raise PricingError("max_price_age_days must be at least 1")
        if self.max_price_ratio < 1:
            raise PricingError("max_price_ratio must be at least 1")
        if not Decimal("-90") <= self.adjust_percent <= Decimal("200"):
            raise PricingError("adjust_percent must be between -90 and 200")
        if self.min_margin_percent < Decimal("-50"):
            raise PricingError("min_margin_percent must be at least -50")
        if self.max_margin_percent is not None and self.max_margin_percent < self.min_margin_percent:
            raise PricingError("max_margin_percent must be above min_margin_percent")
        if self.round_to <= 0:
            raise PricingError("round_to must be positive")
        if not ZERO <= self.vat_percent <= Decimal("30"):
            raise PricingError("vat_percent must be between 0 and 30")

    @classmethod
    def from_dict(cls, data: dict[str, Any] | None) -> PricingSettings:
        allowed = {f.name for f in fields(cls)}
        try:
            return cls(**{k: v for k, v in (data or {}).items() if k in allowed})
        except TypeError as exc:
            raise PricingError(str(exc)) from None

    def as_json(self) -> dict[str, Any]:
        return {k: (str(v) if isinstance(v, Decimal) else v) for k, v in asdict(self).items()}


def load_settings(session: Session) -> tuple[PricingSettings, AppSetting | None]:
    row = session.get(AppSetting, SETTINGS_KEY)
    return PricingSettings.from_dict(row.value if row else None), row


def save_settings(session: Session, settings: PricingSettings, updated_by: str | None) -> AppSetting:
    row = session.get(AppSetting, SETTINGS_KEY)
    if row is None:
        row = AppSetting(key=SETTINGS_KEY)
        session.add(row)
    row.value = settings.as_json()
    row.updated_by = updated_by
    row.updated_at = datetime.now(UTC)
    session.flush()
    return row


# --------------------------------------------------------------------------- inputs


@dataclass
class PriceRow:
    price: Decimal
    currency: str
    price_basis: str
    price_unit_quantity: Decimal | None
    tax_mode: str
    observed_at: datetime
    unit_code: str | None = None  # Antalis web unit code (metadata.price_unit_code)


@dataclass
class CompetitorOffer:
    competitor_key: str
    competitor_name: str
    product_id: int
    title: str | None
    url: str | None
    match_status: str
    row: PriceRow | None


@dataclass
class ApiCost:
    amount: Decimal  # excl. VAT, of the requested quantity
    quantity: Decimal
    unit: str | None
    observed_at: datetime


@dataclass
class ProductInputs:
    product_id: int
    reference: str
    title: str | None
    image_url: str | None
    category: str | None
    list_row: PriceRow | None
    api_cost: ApiCost | None
    offers: list[CompetitorOffer]


LATEST_FIRST_TIERS = """
SELECT DISTINCT ON (product_id) product_id, price, currency, price_basis, price_unit_quantity, tax_mode,
       observed_at, metadata->>'price_unit_code' AS unit_code
FROM latest_price_observations
WHERE product_id = ANY(:ids)
ORDER BY product_id, min_quantity NULLS FIRST, quantity NULLS FIRST, id
"""

LATEST_API_COSTS = """
SELECT DISTINCT ON (product_id) product_id, line_amount, requested_quantity, requested_unit, observed_at
FROM api_price_observations
WHERE product_id = ANY(:ids) AND error_code IS NULL AND line_amount > 0 AND requested_quantity > 0
ORDER BY product_id, observed_at DESC, id DESC
"""


def reference_competitor(session: Session) -> Competitor | None:
    """The competitor whose products are sold in the shop (the one with ``options.shop_export``)."""
    for competitor in session.scalars(select(Competitor).where(Competitor.enabled).order_by(Competitor.id)):
        if sells_in_shop(competitor):
            return competitor
    return None


def load_inputs(
    session: Session, reference_id: int, *, references: list[str] | None = None, search: str | None = None
) -> list[ProductInputs]:
    stmt = select(Product).where(
        Product.competitor_id == reference_id, Product.status == "active", Product.catalog_reference.is_not(None)
    )
    # only the products with an Antalis customer price (pricing API) can be ordered: no web-only product
    stmt = stmt.where(has_api_price())
    if references:
        stmt = stmt.where(Product.catalog_reference.in_(references))
    if search:
        like = f"%{search.strip()}%"
        stmt = stmt.where(Product.title.ilike(like) | Product.catalog_reference.ilike(like))
    products = list(session.scalars(stmt.order_by(Product.id)))
    if not products:
        return []
    ids = [p.id for p in products]
    statuses = ("auto_matched", "validated")
    matches = session.execute(
        select(
            ProductMatch.antalis_product_id,
            ProductMatch.status,
            Product.id,
            Product.title,
            Product.url,
            Competitor.key,
            Competitor.name,
        )
        .join(Product, Product.id == ProductMatch.product_id)
        .join(Competitor, Competitor.id == ProductMatch.competitor_id)
        .where(
            ProductMatch.antalis_product_id.in_(ids),
            ProductMatch.status.in_(statuses),
            Product.status == "active",
        )
    ).all()
    price_ids = ids + [m[2] for m in matches]
    rows: dict[int, PriceRow] = {}
    for chunk in _chunks(price_ids, 5000):
        for r in session.execute(text(LATEST_FIRST_TIERS), {"ids": chunk}).mappings():
            rows[r["product_id"]] = PriceRow(
                price=Decimal(r["price"]),
                currency=r["currency"],
                price_basis=r["price_basis"],
                price_unit_quantity=r["price_unit_quantity"],
                tax_mode=r["tax_mode"],
                observed_at=r["observed_at"],
                unit_code=r["unit_code"],
            )
    costs: dict[int, ApiCost] = {}
    for chunk in _chunks(ids, 5000):
        for r in session.execute(text(LATEST_API_COSTS), {"ids": chunk}).mappings():
            costs[r["product_id"]] = ApiCost(
                Decimal(r["line_amount"]), Decimal(r["requested_quantity"]), r["requested_unit"], r["observed_at"]
            )
    offers: dict[int, list[CompetitorOffer]] = defaultdict(list)
    for antalis_id, status, pid, title, url, key, name in matches:
        offers[antalis_id].append(CompetitorOffer(key, name, pid, title, url, status, rows.get(pid)))
    category_names = {
        cid: name
        for cid, name in session.execute(
            text("SELECT id, name FROM categories WHERE id = ANY(:ids)"),
            {"ids": list({p.category_id for p in products if p.category_id})},
        ).all()
    }
    return [
        ProductInputs(
            product_id=p.id,
            reference=str(p.catalog_reference),
            title=p.title,
            image_url=_first_image(p.images),
            category=category_names.get(p.category_id),
            list_row=rows.get(p.id),
            api_cost=costs.get(p.id),
            offers=sorted(offers.get(p.id, []), key=lambda o: (o.competitor_key, o.product_id)),
        )
        for p in products
    ]


def _chunks(values: list[int], size: int):
    for i in range(0, len(values), size):
        yield values[i : i + size]


def _first_image(images: Any) -> str | None:
    for image in images or []:
        url = image.get("url") if isinstance(image, dict) else image
        if isinstance(url, str) and url:
            return url
    return None


# --------------------------------------------------------------------------- the rule


@dataclass
class OfferQuote:
    competitor_key: str
    competitor_name: str
    product_id: int
    title: str | None
    url: str | None
    match_status: str
    net_price: Decimal | None  # excl. VAT, one sales unit
    observed_at: datetime | None
    used: bool
    excluded_reason: str | None = None


@dataclass
class PriceQuote:
    product_id: int
    reference: str
    title: str | None
    image_url: str | None
    category: str | None
    list_price: Decimal | None
    cost: Decimal | None
    cost_source: str | None  # api (the only source of a cost)
    cost_note: str | None
    reference_price: Decimal | None  # cheapest/median/average of the kept competitor prices
    target_price: Decimal | None  # before the margin limits and rounding
    price: Decimal | None  # final, excl. VAT
    gross_price: Decimal | None
    margin_percent: Decimal | None
    vs_list_percent: Decimal | None  # price compared with the Antalis list price
    rule: str
    explanation: str
    offers: list[OfferQuote]

    @property
    def competitors_used(self) -> int:
        return sum(o.used for o in self.offers)


def net_unit_price(row: PriceRow, vat: Decimal, unknown_is_incl: bool) -> Decimal:
    per = row.price_unit_quantity or Decimal(1)
    net = row.price / (per if per > 0 else Decimal(1))
    if row.tax_mode == "incl_tax" or (row.tax_mode == "unknown" and unknown_is_incl):
        net = net / (1 + vat / HUNDRED)
    return net


def _q(value: Decimal | None, places: str = "0.0001") -> Decimal | None:
    return None if value is None else value.quantize(Decimal(places), rounding=ROUND_HALF_UP)


def round_price(value: Decimal, step: Decimal, *, up: bool = False) -> Decimal:
    units = (value / step).to_integral_value(rounding=ROUND_CEILING if up else ROUND_HALF_UP)
    return (units * step).quantize(Decimal("0.0001"))


def formula_variables(
    cost: Decimal | None,
    list_price: Decimal | None,
    api_cost: Decimal | None,
    kept: list[Decimal],
    kept_by_competitor: dict[str, list[Decimal]],
) -> dict[str, Decimal | None]:
    """The values a formula can use for one product (see ``pricing_formula.VARIABLES``); one
    variable per competitor key too: its cheapest kept price."""
    variables: dict[str, Decimal | None] = {
        "cost": cost,
        "list_price": list_price,
        "api_cost": api_cost,
        "cheapest": min(kept) if kept else None,
        "median": Decimal(statistics.median(kept)) if kept else None,
        "average": sum(kept) / len(kept) if kept else None,
        "highest": max(kept) if kept else None,
        "offers": Decimal(len(kept)),
    }
    for key, prices in kept_by_competitor.items():
        variables[key.lower()] = min(prices)
    return variables


def check_formula(session: Session, settings: PricingSettings) -> None:
    """Unknown variables are refused (a typo would silently give no price)."""
    if settings.mode != "formula":
        return
    keys = {k.lower() for k in session.scalars(select(Competitor.key))}
    try:
        formula = pricing_formula.compile_formula(settings.formula)
        pricing_formula.check_names(formula, keys)
        formula.evaluate(dict.fromkeys([*pricing_formula.VARIABLES, *keys], Decimal(1)))
    except pricing_formula.FormulaError as exc:
        raise PricingError(f"formula: {exc}") from None


def _no_price(
    inputs: ProductInputs, list_price: Decimal | None, note: str | None, offers: list[OfferQuote]
) -> PriceQuote:
    """The quote of a product without a usable Antalis customer price: without cost there is no
    margin to keep, so no price is given."""
    return PriceQuote(
        inputs.product_id,
        inputs.reference,
        inputs.title,
        inputs.image_url,
        inputs.category,
        _q(list_price),
        None,
        None,
        note,
        None,
        None,
        None,
        None,
        None,
        None,
        "no_price",
        "no usable Antalis customer price (pricing API)",
        offers,
    )


def quote(inputs: ProductInputs, settings: PricingSettings, now: datetime | None = None) -> PriceQuote:
    now = now or datetime.now(UTC)
    vat = settings.vat_percent
    list_price = None
    if inputs.list_row is not None and inputs.list_row.price > 0:
        list_price = net_unit_price(inputs.list_row, vat, unknown_is_incl=False)

    # cost: the customer price of the pricing API, never derived from the web price
    cost, source, note = None, None, None
    api = inputs.api_cost
    if api is not None:
        api_unit = api.amount / api.quantity
        web_unit = inputs.list_row.unit_code if inputs.list_row else None
        if api.unit and web_unit and api.unit != web_unit:
            note = f"API price ignored: unit {api.unit}, the web price is per {web_unit}"
        elif list_price is not None and not (
            list_price * API_COST_RANGE[0] <= api_unit <= list_price * API_COST_RANGE[1]
        ):
            note = f"API price ignored: {_q(api_unit, '0.01')} is implausible next to the list price"
        else:
            cost, source = api_unit, "api"

    # competitor prices
    oldest = now - timedelta(days=settings.max_price_age_days)
    offers: list[OfferQuote] = []
    kept: list[Decimal] = []
    kept_by_competitor: dict[str, list[Decimal]] = defaultdict(list)
    for offer in inputs.offers:
        row = offer.row
        net = net_unit_price(row, vat, settings.unknown_tax_is_incl) if row is not None and row.price > 0 else None
        reason = None
        if row is None or net is None:
            reason = "no price"
        elif settings.competitors and offer.competitor_key not in settings.competitors:
            reason = "competitor not used by the rule"
        elif offer.match_status != "validated" and not settings.include_auto_matched:
            reason = "match not validated"
        elif row.currency != "EUR":
            reason = f"price in {row.currency}"
        elif row.price_basis != "unit":
            reason = "price not per unit"
        elif row.observed_at < oldest:
            reason = f"older than {settings.max_price_age_days} days"
        elif list_price is not None and not (
            list_price / settings.max_price_ratio <= net <= list_price * settings.max_price_ratio
        ):
            ratio = net / list_price
            reason = (
                f"{_q(ratio, '0.1')}x the Antalis price: probably another pack size"
                if ratio > 1
                else f"{_q(1 / ratio, '0.1')}x below the Antalis price: probably another pack size"
            )
        if reason is None:
            kept.append(net)
            kept_by_competitor[offer.competitor_key].append(net)
        offers.append(
            OfferQuote(
                offer.competitor_key,
                offer.competitor_name,
                offer.product_id,
                offer.title,
                offer.url,
                offer.match_status,
                _q(net),
                row.observed_at if row else None,
                reason is None,
                reason,
            )
        )

    reference_price = None
    if kept:
        if settings.reference == "cheapest":
            reference_price = min(kept)
        elif settings.reference == "median":
            reference_price = Decimal(statistics.median(kept))
        else:
            reference_price = sum(kept) / len(kept)

    if cost is None:
        return _no_price(inputs, list_price, note, offers)

    # the rule
    up = False
    formula_value: Decimal | None = None
    formula_failed = False
    if settings.mode == "formula":
        formula = pricing_formula.compile_formula(settings.formula)
        variables = formula_variables(cost, list_price, cost, kept, kept_by_competitor)
        try:
            formula_value = formula.evaluate(variables)
        except pricing_formula.FormulaError as exc:
            raise PricingError(f"formula: {exc}") from None
        formula_failed = formula_value is None or formula_value <= 0
    if settings.mode == "formula" and not formula_failed:
        target = formula_value
        rule = "formula"
        used = ", ".join(
            f"{name} {pricing_formula.format_value(variables.get(name))}" for name in sorted(formula.names)
        )
        explanation = f"formula = {_q(target, '0.01')}" + (f" (with {used})" if used else "")
    elif settings.mode == "rule" and reference_price is not None:
        target = reference_price * (1 + settings.adjust_percent / HUNDRED)
        rule = "competitor"
        sign = "+" if settings.adjust_percent >= 0 else ""
        explanation = (
            f"{settings.reference} of {len(kept)} competitor price(s) {_q(reference_price, '0.01')} "
            f"{sign}{settings.adjust_percent.normalize():f} %"
        )
    else:
        target = cost * (1 + settings.fallback_margin_percent / HUNDRED)
        rule = "fallback"
        why = "the formula gives no price" if settings.mode == "formula" else "no usable competitor price"
        explanation = f"{why}: cost + {settings.fallback_margin_percent.normalize():f} %"
    price = target
    floor = cost * (1 + settings.min_margin_percent / HUNDRED)
    if price < floor:
        price, rule, up = floor, "min_margin", True
        explanation += f"; raised to cost + {settings.min_margin_percent.normalize():f} % (minimum margin)"
    elif settings.max_margin_percent is not None:
        ceiling = cost * (1 + settings.max_margin_percent / HUNDRED)
        if price > ceiling:
            price, rule = ceiling, "max_margin"
            explanation += f"; lowered to cost + {settings.max_margin_percent.normalize():f} % (maximum margin)"
    if settings.cap_at_list_price and list_price is not None and price > list_price and rule != "min_margin":
        price, rule = list_price, "list_cap"
        explanation += "; capped at the Antalis price"
    price = round_price(price, settings.round_to, up=up)
    margin = (price - cost) / cost * HUNDRED
    vs_list = (price - list_price) / list_price * HUNDRED if list_price else None
    return PriceQuote(
        inputs.product_id,
        inputs.reference,
        inputs.title,
        inputs.image_url,
        inputs.category,
        _q(list_price),
        _q(cost),
        source,
        note,
        _q(reference_price),
        _q(target),
        price,
        _q(price * (1 + vat / HUNDRED), "0.01"),
        _q(margin, "0.1"),
        _q(vs_list, "0.1"),
        rule,
        explanation,
        offers,
    )


def quote_all(
    session: Session,
    settings: PricingSettings,
    *,
    references: list[str] | None = None,
    search: str | None = None,
) -> list[PriceQuote]:
    competitor = reference_competitor(session)
    if competitor is None:
        raise PricingError("no reference competitor: enable options.shop_export in its configuration")
    now = datetime.now(UTC)
    return [quote(i, settings, now) for i in load_inputs(session, competitor.id, references=references, search=search)]


def summarize(quotes: list[PriceQuote]) -> dict[str, Any]:
    by_rule = {rule: 0 for rule in RULES}
    for q in quotes:
        by_rule[q.rule] += 1
    margins = [q.margin_percent for q in quotes if q.margin_percent is not None]
    vs_list = [q.vs_list_percent for q in quotes if q.vs_list_percent is not None]
    return {
        "products": len(quotes),
        "priced": sum(q.price is not None for q in quotes),
        "with_competitors": sum(q.competitors_used > 0 for q in quotes),
        "by_rule": by_rule,
        "median_margin_percent": _q(Decimal(statistics.median(margins)), "0.1") if margins else None,
        "median_vs_list_percent": _q(Decimal(statistics.median(vs_list)), "0.1") if vs_list else None,
    }

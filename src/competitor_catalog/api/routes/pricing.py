"""Pricing rule of the shop (Pricing page): settings and a preview of the computed prices."""

from __future__ import annotations

from dataclasses import asdict
from decimal import Decimal
from typing import Any

from fastapi import APIRouter, Depends
from sqlalchemy import select

from competitor_catalog.api import schemas
from competitor_catalog.api.deps import ApiError, SessionDep, require_api_key
from competitor_catalog.db.models import Competitor, ShopPrice
from competitor_catalog.services import pricing

router = APIRouter(prefix="/pricing", tags=["pricing"], dependencies=[Depends(require_api_key)])


def _settings_out(session, settings: pricing.PricingSettings, row) -> schemas.PricingSettingsOut:
    reference = pricing.reference_competitor(session)
    others = session.scalars(select(Competitor).order_by(Competitor.name)).all()
    return schemas.PricingSettingsOut(
        **settings.as_json(),
        updated_at=row.updated_at if row else None,
        updated_by=row.updated_by if row else None,
        reference_competitor=reference.key if reference else None,
        competitors_available=[
            {"key": c.key, "name": c.name} for c in others if reference is None or c.id != reference.id
        ],
    )


def _to_settings(session, body: schemas.PricingSettingsIn) -> pricing.PricingSettings:
    try:
        settings = pricing.PricingSettings.from_dict(body.model_dump(exclude={"updated_by"}))
        pricing.check_formula(session, settings)
        return settings
    except pricing.PricingError as exc:
        raise ApiError(422, "invalid_pricing", str(exc)) from None


@router.get("/settings", response_model=schemas.PricingSettingsOut, summary="The saved pricing rule")
def get_settings(session: SessionDep):
    settings, row = pricing.load_settings(session)
    return _settings_out(session, settings, row)


@router.put(
    "/settings",
    response_model=schemas.PricingSettingsOut,
    summary="Save the pricing rule",
    responses={422: {"model": schemas.ErrorResponse}},
)
def save_settings(body: schemas.PricingSettingsSave, session: SessionDep):
    """Used by the next ``shop_price_update`` job (run it, or schedule it on the Planning page)."""
    settings = _to_settings(session, body)
    row = pricing.save_settings(session, settings, body.updated_by)
    session.commit()
    return _settings_out(session, settings, row)


SORTS = {
    "reference": lambda q: (q.reference,),
    "margin": lambda q: (q.margin_percent is None, q.margin_percent or 0),
    "vs_list": lambda q: (q.vs_list_percent is None, q.vs_list_percent or 0),
}


@router.post(
    "/preview",
    response_model=schemas.PricingPreviewOut,
    summary="Compute the prices with the saved rule, or with an unsaved one (nothing is saved)",
    responses={422: {"model": schemas.ErrorResponse}},
)
def preview(body: schemas.PricingPreviewIn, session: SessionDep):
    """Every active reference product is priced; ``summary`` covers them all, ``items`` the page of
    the filtered ones. ``shop_price`` is the price last sent to the shop (``change`` sorts the
    biggest differences first)."""
    settings = _to_settings(session, body.settings) if body.settings is not None else pricing.load_settings(session)[0]
    try:
        quotes = pricing.quote_all(session, settings)
    except pricing.PricingError as exc:
        raise ApiError(409, "pricing_unavailable", str(exc)) from None
    sent = {
        row.product_id: row
        for row in session.scalars(select(ShopPrice).where(ShopPrice.product_id.in_([q.product_id for q in quotes])))
    }
    summary = pricing.summarize(quotes)
    summary["changes"] = sum(
        1 for q in quotes if q.price is not None and q.product_id in sent and sent[q.product_id].net_price != q.price
    )
    items = quotes
    if body.search:
        needle = body.search.strip().lower()
        items = [q for q in items if needle in q.reference.lower() or needle in (q.title or "").lower()]
    if body.rule:
        items = [q for q in items if q.rule == body.rule]
    if body.with_competitors is not None:
        items = [q for q in items if (q.competitors_used > 0) == body.with_competitors]
    if body.sort == "change":

        def change(q: pricing.PriceQuote) -> tuple[bool, Decimal]:
            row = sent.get(q.product_id)
            if row is None or q.price is None or not row.net_price:
                return (True, Decimal(0))
            return (False, -abs((q.price - row.net_price) / row.net_price))

        items = sorted(items, key=change)
    else:
        items = sorted(items, key=SORTS[body.sort])
    page = items[body.offset : body.offset + body.limit]
    return schemas.PricingPreviewOut(
        summary=schemas.PricingSummaryOut(**summary),
        total=len(items),
        items=[_quote_out(q, sent.get(q.product_id)) for q in page],
    )


def _quote_out(q: pricing.PriceQuote, sent: ShopPrice | None) -> schemas.PriceQuoteOut:
    data: dict[str, Any] = asdict(q)
    return schemas.PriceQuoteOut(
        **data,
        shop_price=sent.net_price if sent else None,
        shop_price_at=sent.pushed_at if sent else None,
    )

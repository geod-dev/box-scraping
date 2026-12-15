"""The pricing rule (pure: no database)."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from decimal import Decimal

import pytest

from competitor_catalog.services.pricing import (
    ApiCost,
    CompetitorOffer,
    PriceRow,
    PricingError,
    PricingSettings,
    ProductInputs,
    quote,
    round_price,
    summarize,
)

NOW = datetime(2026, 12, 6, tzinfo=UTC)
D = Decimal


def row(price, *, tax="excl_tax", basis="unit", per=None, days=1, unit=None, currency="EUR") -> PriceRow:
    return PriceRow(D(str(price)), currency, basis, per, tax, NOW - timedelta(days=days), unit)


def offer(key, price, status="validated", **kw) -> CompetitorOffer:
    return CompetitorOffer(key, key.title(), hash(key) % 1000, f"{key} product", None, status, row(price, **kw))


def inputs(list_price=10, offers=(), api=None, unit="KAR", cost=None) -> ProductInputs:
    """``cost``: the Antalis customer price of one unit, as the pricing API answered it (no cost, no price)."""
    if cost is not None:
        api = ApiCost(D(str(cost)), D(1), unit, NOW)
    return ProductInputs(
        1,
        "123456",
        "Carton",
        None,
        "Cartons",
        row(list_price, unit=unit) if list_price is not None else None,
        api,
        list(offers),
    )


def test_follows_the_cheapest_competitor_minus_the_adjustment():
    q = quote(inputs(10, [offer("cenpac", 9), offer("carton", 9.5)], cost=7), PricingSettings(), NOW)  # floor 7.70
    assert q.rule == "competitor"
    assert q.reference_price == D("9.0000")
    assert q.price == D("8.7300")  # 9 - 3 %
    assert q.cost_source == "api" and q.cost == D("7.0000")
    assert q.competitors_used == 2
    # a cost of 10: 8.73 < 10 + 10 % -> raised to the floor
    assert quote(inputs(10, [offer("cenpac", 9)], cost=10), PricingSettings(), NOW).price == D("11.0000")


def test_minimum_margin_raises_the_price_and_rounds_up():
    q = quote(inputs(10, [offer("cenpac", 7.5)], cost=7), PricingSettings(), NOW)  # cost 7.00 -> floor 7.70
    assert q.rule == "min_margin"
    assert q.price == D("7.7000")
    assert q.margin_percent == D("10.0")


def test_competitor_price_kept_when_above_the_floor():
    # cost 6.00 -> floor 6.60
    q = quote(inputs(10, [offer("cenpac", 9), offer("carton", 8)], cost=6), PricingSettings(), NOW)
    assert (q.rule, q.price) == ("competitor", D("7.7600"))  # 8 - 3 %
    assert q.vs_list_percent == D("-22.4")


def test_median_and_average_references():
    offers = [offer("a", 8), offer("b", 9), offer("c", 13)]
    base = {"adjust_percent": D("0")}
    assert quote(inputs(10, offers, cost=5), PricingSettings(reference="median", **base), NOW).price == D("9.0000")
    assert quote(inputs(10, offers, cost=5), PricingSettings(reference="average", **base), NOW).price == D("10.0000")


def test_api_cost_is_used_when_same_unit_and_plausible():
    api = ApiCost(D("60"), D("10"), "KAR", NOW)  # 6.00 per carton
    q = quote(inputs(10, [offer("cenpac", 9)], api=api), PricingSettings(), NOW)
    assert (q.cost_source, q.cost) == ("api", D("6.0000"))
    assert q.price == D("8.7300") and q.rule == "competitor"


def test_api_cost_of_another_unit_or_implausible_is_ignored_and_the_product_gets_no_price():
    # never a cost derived from the web price: without a usable customer price, no price at all
    offers = [offer("cenpac", 9)]
    other_unit = quote(inputs(10, offers, api=ApiCost(D("6"), D("1"), "ST", NOW)), PricingSettings(), NOW)
    assert other_unit.cost is None and other_unit.cost_source is None and other_unit.price is None
    assert other_unit.rule == "no_price" and "unit ST" in other_unit.cost_note
    assert [o.used for o in other_unit.offers] == [True]  # the competitor prices are still shown
    absurd = quote(inputs(10, offers, api=ApiCost(D("0.5"), D("1"), None, NOW)), PricingSettings(), NOW)
    assert absurd.cost is None and absurd.price is None and "implausible" in absurd.cost_note


def test_competitor_prices_excluded_with_their_reason():
    offers = [
        offer("old", 9, days=100),
        offer("pack", 45),  # 4.5x the Antalis price: another pack size
        offer("tiny", 1),
        offer("total", 9, basis="total"),
        offer("auto", 9, status="auto_matched"),
        offer("ttc", 12),
    ]
    q = quote(inputs(10, offers, cost=5), PricingSettings(include_auto_matched=False), NOW)
    reasons = {o.competitor_key: o.excluded_reason for o in q.offers}
    assert reasons["old"] == "older than 60 days"
    assert "4.5x the Antalis price" in reasons["pack"]
    assert "below the Antalis price" in reasons["tiny"]
    assert reasons["total"] == "price not per unit"
    assert reasons["auto"] == "match not validated"
    assert reasons["ttc"] is None
    assert q.reference_price == D("12.0000")


def test_incl_tax_and_unknown_tax_prices_are_brought_to_excl_tax():
    q = quote(inputs(10, [offer("ttc", 12, tax="incl_tax")], cost=5), PricingSettings(), NOW)
    assert q.reference_price == D("10.0000")
    unknown = [offer("x", 12, tax="unknown")]
    assert quote(inputs(10, unknown, cost=5), PricingSettings(), NOW).reference_price == D("12.0000")
    settings = PricingSettings(unknown_tax_is_incl=True)
    assert quote(inputs(10, unknown, cost=5), settings, NOW).reference_price == D("10.0000")


def test_only_the_chosen_competitors_are_followed():
    settings = PricingSettings(competitors=["carton"])
    q = quote(inputs(10, [offer("cenpac", 8), offer("carton", 9)], cost=5), settings, NOW)
    assert q.reference_price == D("9.0000")
    assert {o.competitor_key: o.used for o in q.offers} == {"carton": True, "cenpac": False}


def test_fallback_without_competitor_and_no_price_without_a_customer_price():
    q = quote(inputs(10, cost=8), PricingSettings(), NOW)
    assert (q.rule, q.price) == ("fallback", D("10.0000"))  # cost 8 + 25 %
    # no customer price: no price, even with competitors to follow and a web price
    for no_cost in (inputs(10, [offer("cenpac", 9)]), inputs(None)):
        nothing = quote(no_cost, PricingSettings(), NOW)
        assert (nothing.rule, nothing.price, nothing.cost) == ("no_price", None, None)


def test_maximum_margin_and_list_price_cap():
    settings = PricingSettings(max_margin_percent=D("50"), adjust_percent=D("0"))
    q = quote(inputs(10, [offer("cenpac", 9)], cost=5), settings, NOW)
    assert (q.rule, q.price) == ("max_margin", D("7.5000"))
    capped = PricingSettings(adjust_percent=D("10"), cap_at_list_price=True)
    q = quote(inputs(10, [offer("cenpac", 9.8)], cost=5), capped, NOW)
    assert (q.rule, q.price) == ("list_cap", D("10.0000"))


def test_price_per_several_units_is_brought_to_one_unit():
    q = quote(inputs(10, [offer("cenpac", 900, per=D("100"))], cost=5), PricingSettings(), NOW)
    assert q.reference_price == D("9.0000")


def test_rounding_steps():
    assert round_price(D("8.7349"), D("0.05")) == D("8.7500")
    assert round_price(D("8.7301"), D("0.10"), up=True) == D("8.8000")
    assert round_price(D("8.7349"), D("0.01")) == D("8.7300")


def test_settings_are_validated_and_serialized():
    with pytest.raises(PricingError):
        PricingSettings(reference="lowest")
    with pytest.raises(PricingError):
        PricingSettings(min_margin_percent=D("20"), max_margin_percent=D("10"))
    settings = PricingSettings.from_dict({"adjust_percent": "-5", "competitors": ["b", "a", "a"], "unknown": 1})
    assert settings.adjust_percent == D("-5") and settings.competitors == ["a", "b"]
    assert PricingSettings.from_dict(settings.as_json()) == settings


def test_summary_counts_the_rules():
    quotes = [
        quote(inputs(10, [offer("a", 9)], cost=5), PricingSettings(), NOW),
        quote(inputs(10, cost=5), PricingSettings(), NOW),
        quote(inputs(None), PricingSettings(), NOW),
    ]
    summary = summarize(quotes)
    assert summary["products"] == 3 and summary["priced"] == 2 and summary["with_competitors"] == 1
    assert summary["by_rule"]["competitor"] == 1 and summary["by_rule"]["fallback"] == 1
    assert summary["by_rule"]["no_price"] == 1

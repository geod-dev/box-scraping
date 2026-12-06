"""Price formulas (pure: no database)."""

from __future__ import annotations

from decimal import Decimal

import pytest

from competitor_catalog.services.pricing import PricingError, PricingSettings, quote
from competitor_catalog.services.pricing_formula import FormulaError, check_names, compile_formula
from tests.test_pricing import NOW, inputs, offer

D = Decimal


def ev(source, **variables):
    return compile_formula(source).evaluate({k: (None if v is None else D(str(v))) for k, v in variables.items()})


def test_arithmetic_functions_and_conditions():
    assert ev("cost * 1.2 + 0.5", cost=10) == D("12.5")
    assert ev("max(cheapest * 0.97, cost * 1.10)", cheapest=10, cost=9) == D("9.90")
    assert ev("min(cheapest, list_price)", cheapest=12, list_price=11) == D("11")
    assert ev("if(offers > 0, cheapest, cost * 2)", offers=0, cheapest=None, cost=3) == D("6")
    assert ev("IF(offers >= 2 and cheapest < cost * 1.5, median, cost)", offers=2, cheapest=10, median=11, cost=8) == D(
        "11"
    )
    assert ev("cheapest if offers else cost", offers=0, cheapest=None, cost=4) == D("4")
    assert ev("round_to(cost * 1.234, 0.05)", cost=10) == D("12.35")
    assert ev("round_up(cost, 0.1)", cost=D("1.01")) == D("1.1")
    assert ev("round_down(cost, 1)", cost=D("9.99")) == D("9")
    assert ev("-cost + abs(-2)", cost=1) == D("1")


def test_missing_values_propagate_and_are_skipped_by_min_max():
    assert ev("cheapest * 0.97", cheapest=None) is None
    assert ev("max(cheapest * 0.97, cost * 1.1)", cheapest=None, cost=10) == D("11.0")
    assert ev("coalesce(cenpac_fr, median, cost)", cenpac_fr=None, median=None, cost=5) == D("5")
    assert ev("cost / 0", cost=1) is None
    assert ev("if(cheapest > 1, 1, 2)", cheapest=None) == D("2")  # comparison with missing: false


@pytest.mark.parametrize(
    ("source", "message"),
    [
        ("", "empty"),
        ("cost *", "syntax error"),
        ("cost ** 2", r"\*\*"),
        ("cost.real", "dot"),
        ("__import__('os')", "unknown function"),
        ("open(1)", "unknown function"),
        ("min()", "wrong number"),
        ("if(cost)", "wrong number"),
        ("'abc'", "only numbers"),
        ("[cost]", "list"),
        ("cost % 2", "not allowed"),
    ],
)
def test_unsafe_or_invalid_formulas_are_refused(source, message):
    with pytest.raises(FormulaError, match=message):
        compile_formula(source)


def test_unknown_variables_are_refused():
    formula = compile_formula("min(cenpac_fr, chepest)")
    with pytest.raises(FormulaError, match="unknown variable chepest"):
        check_names(formula, {"cenpac_fr"})
    check_names(compile_formula("min(cenpac_fr, cheapest)"), {"cenpac_fr"})


def test_formula_mode_prices_and_explains():
    settings = PricingSettings(mode="formula", formula="cenpac * 0.95", list_discount_percent=D("30"))
    q = quote(inputs(10, [offer("cenpac", 9), offer("carton", 8.5)]), settings, NOW)
    assert q.rule == "formula"
    assert q.price == D("8.5500")
    assert q.explanation == "formula = 8.55 (with cenpac 9)"


def test_formula_mode_keeps_the_margin_limits_and_falls_back():
    settings = PricingSettings(mode="formula", formula="cheapest * 0.5", list_discount_percent=D("30"))
    q = quote(inputs(10, [offer("cenpac", 9)]), settings, NOW)
    assert q.rule == "min_margin" and q.price == D("7.7000")  # cost 7 + 10 %
    q = quote(inputs(10, []), settings, NOW)  # no competitor: the formula gives nothing
    assert q.rule == "fallback" and q.price == D("8.7500")
    assert q.explanation.startswith("the formula gives no price")


def test_formula_is_validated_only_in_formula_mode():
    PricingSettings(mode="rule", formula="cost **")
    with pytest.raises(PricingError, match="formula: syntax error"):
        PricingSettings(mode="formula", formula="cost **")
    with pytest.raises(PricingError, match="mode"):
        PricingSettings(mode="magic")
    settings = PricingSettings(mode="formula", formula="offers > 0", list_discount_percent=D("30"))
    with pytest.raises(PricingError, match="true/false"):
        quote(inputs(10, [offer("cenpac", 9)]), settings, NOW)

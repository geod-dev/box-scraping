"""Price formulas written in the console (Pricing page, mode "formula").

A formula is a small expression, spreadsheet style::

    if(offers > 0, max(cheapest * 0.97, cost * 1.10), cost * 1.25)

It is parsed with :mod:`ast` and evaluated by a whitelist walker: numbers, variables, ``+ - * /``,
comparisons, ``and``/``or``/``not`` and the functions of :data:`FUNCTIONS`. No attribute,
subscript, power, lambda or call to anything else. Every value is a :class:`~decimal.Decimal`
or *missing* (``None``): a missing value (e.g. ``cheapest`` without competitor price) makes
arithmetic missing too, ``min``/``max`` skip it, ``coalesce`` picks the first present value and
a comparison with it is false. A formula that ends missing gives no price (the rule's fallback
then applies).
"""

from __future__ import annotations

import ast
import re
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from decimal import ROUND_CEILING, ROUND_FLOOR, ROUND_HALF_UP, Decimal, DivisionByZero, InvalidOperation
from functools import lru_cache

MAX_LENGTH = 1000
MAX_NODES = 300

Value = Decimal | bool | None

# Variables always available; the competitor keys (e.g. ``cenpac_fr``) are added per product.
VARIABLES: dict[str, str] = {
    "cost": "our cost excl. VAT (Antalis customer price, or web price minus the purchase discount)",
    "list_price": "Antalis web price excl. VAT",
    "api_cost": "Antalis customer price from the pricing API (missing when there is none)",
    "cheapest": "cheapest kept competitor price",
    "median": "median of the kept competitor prices",
    "average": "average of the kept competitor prices",
    "highest": "highest kept competitor price",
    "offers": "number of kept competitor prices (0 when none)",
}


class FormulaError(ValueError):
    pass


def _present(values: tuple[Value, ...]) -> list[Decimal]:
    return [v for v in values if v is not None and not isinstance(v, bool)]


def _min(*values: Value) -> Value:
    kept = _present(values)
    return min(kept) if kept else None


def _max(*values: Value) -> Value:
    kept = _present(values)
    return max(kept) if kept else None


def _round(mode: str) -> Callable[..., Value]:
    def fn(value: Value, step: Value = Decimal("0.01")) -> Value:
        if value is None or step is None or isinstance(value, bool) or isinstance(step, bool) or step <= 0:
            return None
        return (value / step).to_integral_value(rounding=mode) * step

    return fn


def _if(condition: Value, then: Value, otherwise: Value = None) -> Value:
    return then if _truthy(condition) else otherwise


def _coalesce(*values: Value) -> Value:
    return next((v for v in values if v is not None), None)


def _abs(value: Value) -> Value:
    return None if value is None or isinstance(value, bool) else abs(value)


FUNCTIONS: dict[str, tuple[Callable[..., Value], str]] = {
    "min": (_min, "min(a, b, …): smallest present value"),
    "max": (_max, "max(a, b, …): largest present value"),
    "if": (_if, "if(condition, then, otherwise)"),
    "coalesce": (_coalesce, "coalesce(a, b, …): first present value"),
    "round_to": (_round(ROUND_HALF_UP), "round_to(x, 0.05): nearest multiple"),
    "round_up": (_round(ROUND_CEILING), "round_up(x, 0.10): next multiple up"),
    "round_down": (_round(ROUND_FLOOR), "round_down(x, 1): next multiple down"),
    "abs": (_abs, "abs(x)"),
}

ARITY: dict[str, tuple[int, int]] = {
    "min": (1, 50),
    "max": (1, 50),
    "if": (2, 3),
    "coalesce": (1, 50),
    "round_to": (1, 2),
    "round_up": (1, 2),
    "round_down": (1, 2),
    "abs": (1, 1),
}

# ``if`` is a Python keyword: ``if(`` is renamed before parsing.
_IF_CALL = re.compile(r"\bif\s*\(", re.IGNORECASE)
_IF_NAME = "if_"


def _truthy(value: Value) -> bool:
    if value is None:
        return False
    return bool(value)


@dataclass(frozen=True)
class Formula:
    source: str
    tree: ast.Expression
    names: frozenset[str]  # variables used

    def evaluate(self, variables: Mapping[str, Value]) -> Decimal | None:
        result = _eval(self.tree.body, variables)
        if isinstance(result, bool):
            raise FormulaError("the formula gives true/false, not a price")
        return result


@lru_cache(maxsize=64)
def compile_formula(source: str) -> Formula:
    text = (source or "").strip()
    if not text:
        raise FormulaError("the formula is empty")
    if len(text) > MAX_LENGTH:
        raise FormulaError(f"the formula is longer than {MAX_LENGTH} characters")
    prepared = _IF_CALL.sub(f"{_IF_NAME}(", text)
    try:
        tree = ast.parse(prepared, mode="eval")
    except SyntaxError as exc:
        column = f" (near character {exc.offset})" if exc.offset else ""
        raise FormulaError(f"syntax error{column}: check the parentheses, commas and operators") from None
    nodes = list(ast.walk(tree))
    if len(nodes) > MAX_NODES:
        raise FormulaError("the formula is too long")
    names: set[str] = set()
    for node in nodes:
        if isinstance(node, ast.Call):
            name = node.func.id.lower() if isinstance(node.func, ast.Name) else None
            if name == _IF_NAME:
                name = "if"
            if name not in FUNCTIONS:
                label = node.func.id if isinstance(node.func, ast.Name) else "this call"
                raise FormulaError(f"unknown function {label}: use {', '.join(FUNCTIONS)}")
            if node.keywords:
                raise FormulaError(f"{name}(): no named arguments")
            low, high = ARITY[name]
            if not low <= len(node.args) <= high:
                raise FormulaError(f"{name}(): wrong number of arguments ({FUNCTIONS[name][1]})")
        elif isinstance(node, ast.Name):
            if not any(isinstance(p, ast.Call) and p.func is node for p in nodes):
                names.add(node.id.lower())
        elif isinstance(node, ast.Constant):
            if isinstance(node.value, bool) or not isinstance(node.value, int | float):
                raise FormulaError("only numbers are allowed as constants")
        elif not isinstance(node, _ALLOWED):
            raise FormulaError(f"{_describe(node)} is not allowed in a formula")
    return Formula(text, tree, frozenset(names))


def check_names(formula: Formula, extra: set[str]) -> None:
    unknown = sorted(formula.names - set(VARIABLES) - extra)
    if unknown:
        raise FormulaError(f"unknown variable {', '.join(unknown)}: use {', '.join([*VARIABLES, *sorted(extra)])}")


_ALLOWED = (
    ast.Expression,
    ast.BinOp,
    ast.UnaryOp,
    ast.BoolOp,
    ast.Compare,
    ast.IfExp,
    ast.Load,
    ast.Add,
    ast.Sub,
    ast.Mult,
    ast.Div,
    ast.USub,
    ast.UAdd,
    ast.Not,
    ast.And,
    ast.Or,
    ast.Lt,
    ast.LtE,
    ast.Gt,
    ast.GtE,
    ast.Eq,
    ast.NotEq,
)


def _describe(node: ast.AST) -> str:
    return {
        "Pow": "**",
        "Mod": "%",
        "FloorDiv": "//",
        "Attribute": "a dot (.)",
        "Subscript": "[ ]",
        "Lambda": "lambda",
        "List": "a list",
        "Tuple": "a list",
    }.get(type(node).__name__, type(node).__name__)


def _number(value: Value) -> Decimal | None:
    if value is None:
        return None
    if isinstance(value, bool):
        return Decimal(int(value))
    return value


def _eval(node: ast.AST, variables: Mapping[str, Value]) -> Value:
    if isinstance(node, ast.Constant):
        return Decimal(str(node.value))
    if isinstance(node, ast.Name):
        return variables.get(node.id.lower())
    if isinstance(node, ast.UnaryOp):
        value = _eval(node.operand, variables)
        if isinstance(node.op, ast.Not):
            return not _truthy(value)
        number = _number(value)
        if number is None:
            return None
        return -number if isinstance(node.op, ast.USub) else number
    if isinstance(node, ast.BinOp):
        left, right = _number(_eval(node.left, variables)), _number(_eval(node.right, variables))
        if left is None or right is None:
            return None
        try:
            if isinstance(node.op, ast.Add):
                return left + right
            if isinstance(node.op, ast.Sub):
                return left - right
            if isinstance(node.op, ast.Mult):
                return left * right
            if isinstance(node.op, ast.Div):
                return None if right == 0 else left / right
        except (InvalidOperation, DivisionByZero):
            return None
        raise FormulaError("operator not allowed")
    if isinstance(node, ast.BoolOp):
        values = [_eval(v, variables) for v in node.values]
        if isinstance(node.op, ast.And):
            return all(_truthy(v) for v in values)
        return any(_truthy(v) for v in values)
    if isinstance(node, ast.Compare):
        left = _number(_eval(node.left, variables))
        for op, comparator in zip(node.ops, node.comparators, strict=True):
            right = _number(_eval(comparator, variables))
            if left is None or right is None:
                return False
            ok = {
                ast.Lt: left < right,
                ast.LtE: left <= right,
                ast.Gt: left > right,
                ast.GtE: left >= right,
                ast.Eq: left == right,
                ast.NotEq: left != right,
            }[type(op)]
            if not ok:
                return False
            left = right
        return True
    if isinstance(node, ast.IfExp):
        return _eval(node.body if _truthy(_eval(node.test, variables)) else node.orelse, variables)
    if isinstance(node, ast.Call) and isinstance(node.func, ast.Name):
        name = node.func.id.lower()
        fn = FUNCTIONS["if" if name == _IF_NAME else name][0]
        args = [_eval(a, variables) for a in node.args]
        try:
            return fn(*args)
        except TypeError:
            raise FormulaError(f"{name}(): wrong number of arguments") from None
    raise FormulaError("not allowed in a formula")


def format_value(value: Value) -> str:
    if value is None:
        return "missing"
    if isinstance(value, bool):
        return "true" if value else "false"
    return (
        f"{value.quantize(Decimal('0.01'), rounding=ROUND_HALF_UP)}"
        if value != value.to_integral_value()
        else f"{int(value)}"
    )

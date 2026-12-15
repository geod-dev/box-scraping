"""Operation C: prices from the competitor's own pricing API (Antalis customer prices).

No web page is fetched: the stored products (their catalog reference = the Antalis product
number, and the price unit read on the e-shop) are sent in batches to the Antalis "Stock and
Price Enquiry" web service, which prices many products per call. Every answered line becomes
one row of ``api_price_observations``, next to (never replacing) the scraped web prices.

The API rejects a whole enquiry (header error 0001) when one of its lines is wrong: the wrong
lines carry their own error code, the others come back unpriced. The task then asks the others
again without the wrong lines (in two halves when the answer does not name them). A line
refused for its unit or quantity (0005, 0013), rejected alone (0001) or answered without a price
is asked again once with the fallback unit (``fallback_unit``, quantity 1).
Lines refused for another reason (unknown product, not available...) are stored with their
error code and no price.

Configured per competitor in ``options.api_pricing`` of its YAML file; credentials come from
the environment (see :mod:`competitor_catalog.antalis_api`).
"""

from __future__ import annotations

import logging
import time
from collections import Counter
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field
from datetime import timedelta
from decimal import Decimal, InvalidOperation
from typing import Any

from sqlalchemy import Select, exists, func, select
from sqlalchemy.dialects.postgresql import distinct_on
from sqlalchemy.orm import Session, aliased, sessionmaker

from competitor_catalog.antalis_api import (
    ILLEGAL_QUANTITY,
    NO_ERROR,
    NO_PRICE,
    REJECTED,
    UNKNOWN_UNIT,
    AntalisApiAuthError,
    AntalisApiCredentials,
    AntalisApiError,
    AntalisPriceClient,
    EnquiryLine,
    EnquiryResult,
    LinePrice,
)
from competitor_catalog.core.config import CompetitorConfig
from competitor_catalog.db import repositories as repo
from competitor_catalog.db.models import ApiPriceObservation, Competitor, Product
from competitor_catalog.db.session import transaction
from competitor_catalog.services.runs import RunObserver, utcnow

log = logging.getLogger(__name__)

SOURCE = "antalis_stock_price"
STEP = "fetch_api_prices"
# Answers asked again once with the fallback unit and quantity 1: the unit/quantity read on the
# e-shop page may not be the ones the API expects.
RETRY_WITH_FALLBACK_UNIT = (UNKNOWN_UNIT, ILLEGAL_QUANTITY, NO_PRICE, REJECTED)
MAX_CONSECUTIVE_BATCH_FAILURES = 3


@dataclass(frozen=True)
class Reply:
    """The answer to one line, and the enquiry it came in (currency, order-level charges)."""

    price: LinePrice
    enquiry: EnquiryResult


class ApiPricingError(Exception):
    """The API price refresh cannot run; ``code`` is a stable refusal code."""

    def __init__(self, code: str, message: str):
        super().__init__(message)
        self.code = code
        self.message = message


@dataclass(frozen=True)
class ApiPricingConfig:
    """``options.api_pricing`` of a competitor config."""

    enabled: bool = False
    url: str | None = None  # default: the production endpoint (ANTALIS_API_URL overrides)
    batch_size: int = 100  # products per enquiry (the API has no documented maximum; lineNr has 3 digits)
    request_interval_seconds: float = 0.0  # minimum time between two enquiries (the API has no rate limit)
    timeout_seconds: float = 120.0
    max_attempts: int = 3
    # Requested delivery date, in working days from today (the availability is given for that
    # date); null = no date sent.
    delivery_days: int | None = 1
    # Order unit of the products the e-shop shows no unit for, and of the second attempt of a
    # refused line. An empty unit is refused (0013) since December 2026; ZBX (the sales unit) was
    # accepted for every product tried, whatever unit it is priced in.
    fallback_unit: str = "ZBX"

    @classmethod
    def from_options(cls, options: dict[str, Any] | None) -> ApiPricingConfig:
        raw = (options or {}).get("api_pricing") or {}
        if not isinstance(raw, dict):
            return cls()
        allowed = {f for f in cls.__dataclass_fields__}
        values = {k: v for k, v in raw.items() if k in allowed}
        config = cls(**values)
        if not 1 <= int(config.batch_size) <= 999:
            raise ValueError("api_pricing.batch_size must be between 1 and 999")
        return config


def pricing_config(competitor: Competitor | CompetitorConfig) -> ApiPricingConfig:
    if isinstance(competitor, CompetitorConfig):
        options = competitor.options
    else:
        options = (competitor.config or {}).get("options")
    try:
        return ApiPricingConfig.from_options(options)
    except (TypeError, ValueError):
        return ApiPricingConfig()


def supports_api_pricing(competitor: Competitor | CompetitorConfig) -> bool:
    return pricing_config(competitor).enabled


def credentials(config: ApiPricingConfig) -> AntalisApiCredentials | None:
    return AntalisApiCredentials.from_env(default_url=config.url)


def refusal(competitor: Competitor) -> str | None:
    """None when an API price refresh can run for this competitor, else the refusal code."""
    if not supports_api_pricing(competitor):
        return "api_pricing_unsupported"
    try:
        if credentials(pricing_config(competitor)) is None:
            return "api_pricing_not_configured"
    except Exception:
        return "api_pricing_not_configured"
    return None


REFUSALS = {
    "api_pricing_unsupported": "this competitor has no pricing API (options.api_pricing of its config)",
    "api_pricing_not_configured": "the pricing API credentials are not set (ANTALIS_API_USER / ANTALIS_API_PASSWORD)",
}


@dataclass
class ApiPriceRefreshOptions:
    category: str | None = None  # category id, external id or URL: the whole subtree
    references: list[str] = field(default_factory=list)
    skip_fresh_hours: float | None = None  # skip products priced by the API less than N hours ago
    include_missing: bool = False
    # False: leave out the products whose latest API answer was an error or had no price (they
    # make the API reject whole enquiries, which are then asked again in pieces). Products never
    # asked before are always included.
    include_failed: bool = True
    limit: int | None = None


@dataclass
class ApiPriceRefreshResult:
    status: str
    counters: dict[str, Any]
    product_ids: list[int]
    error: str | None = None


def has_api_price():
    """Condition: the pricing API gave a price for the product at least once (what the shop and the
    pricing need: only the customer prices can be ordered, never the web prices)."""
    return exists().where(
        ApiPriceObservation.product_id == Product.id,
        ApiPriceObservation.error_code.is_(None),
        ApiPriceObservation.line_amount > 0,
        ApiPriceObservation.requested_quantity > 0,
    )


def _last_answer_failed():
    """Condition: the latest API observation of the product holds an error code."""
    last = aliased(ApiPriceObservation)
    later = aliased(ApiPriceObservation)
    newer = exists().where(
        later.product_id == last.product_id,
        (later.observed_at > last.observed_at) | ((later.observed_at == last.observed_at) & (later.id > last.id)),
    )
    return exists().where(last.product_id == Product.id, last.error_code.is_not(None), ~newer)


def select_products_stmt(
    session: Session, competitor_id: int, options: ApiPriceRefreshOptions
) -> Select[tuple[Product]]:
    stmt = select(Product).where(Product.competitor_id == competitor_id, Product.catalog_reference.is_not(None))
    if not options.include_missing:
        stmt = stmt.where(Product.status == "active")
    if options.category:
        category = repo.find_category_by_any(session, competitor_id, str(options.category))
        if category is None:
            raise ApiPricingError("invalid_options", f"unknown category {options.category!r}")
        stmt = stmt.where(Product.id.in_(repo.category_scope_product_ids([category.id])))
    if options.references:
        stmt = stmt.where(Product.catalog_reference.in_(options.references))
    if options.skip_fresh_hours is not None:
        cutoff = utcnow() - timedelta(hours=float(options.skip_fresh_hours))
        fresh = exists().where(
            ApiPriceObservation.product_id == Product.id,
            ApiPriceObservation.observed_at >= cutoff,
            ApiPriceObservation.error_code.is_(None),
        )
        stmt = stmt.where(~fresh)
    if not options.include_failed:
        stmt = stmt.where(~_last_answer_failed())
    stmt = stmt.order_by(Product.id)
    if options.limit:
        stmt = stmt.limit(options.limit)
    return stmt


def count_selection(session: Session, competitor_id: int, options: dict[str, Any]) -> int:
    allowed = ApiPriceRefreshOptions.__dataclass_fields__
    built = ApiPriceRefreshOptions(**{k: v for k, v in options.items() if k in allowed})
    try:
        stmt = select_products_stmt(session, competitor_id, built)
    except ApiPricingError:
        return 0
    return session.scalar(select(func.count()).select_from(stmt.subquery())) or 0


def enquiry_line(product: Product, fallback_unit: str) -> EnquiryLine:
    """The line asking the price of one stored product: its Antalis number, the price unit the
    e-shop shows (``extra.price_unit.unitCode``) and that unit's minimum order quantity; without
    a unit on the e-shop, ``fallback_unit`` and quantity 1."""
    unit_info = (product.extra or {}).get("price_unit") or {}
    unit = str(unit_info.get("unitCode") or "").strip() if isinstance(unit_info, dict) else ""
    if not unit:
        return EnquiryLine(str(product.catalog_reference).strip(), fallback_unit, Decimal(1))
    quantity = Decimal(1)
    if isinstance(unit_info, dict) and unit_info.get("minOrderQty") is not None:
        try:
            moq = Decimal(str(unit_info["minOrderQty"]))
            if moq > 0:
                quantity = moq
        except InvalidOperation:
            pass
    return EnquiryLine(product_id=str(product.catalog_reference).strip(), order_unit=unit, quantity=quantity)


Enquire = Callable[[Sequence[EnquiryLine]], EnquiryResult]


class ApiPriceRefresh:
    def __init__(
        self,
        factory: sessionmaker[Session],
        competitor_id: int,
        enquire: Enquire,
        config: ApiPricingConfig,
        observer: RunObserver | None = None,
        *,
        job_id: int | None = None,
        sleep: Callable[[float], None] = time.sleep,
    ):
        self.factory = factory
        self.competitor_id = competitor_id
        self.enquire = enquire
        self.config = config
        self.observer = observer or RunObserver()
        self.job_id = job_id
        self.sleep = sleep
        self.counters: Counter[str] = Counter()
        self.error_codes: Counter[str] = Counter()
        self.last_error: str | None = None
        self.diagnostics: dict[str, Any] = {}  # samples kept in the job counters to diagnose answers
        self._first_attempts: dict[int, dict[str, Any]] = {}  # product id -> first answer, when asked again
        self._last_request: float | None = None

    def snapshot(self) -> dict[str, Any]:
        data: dict[str, Any] = dict(self.counters)
        if self.error_codes:
            data["api_error_codes"] = dict(self.error_codes)
        data.update(self.diagnostics)
        return data

    def run(self, options: ApiPriceRefreshOptions | None = None) -> ApiPriceRefreshResult:
        options = options or ApiPriceRefreshOptions()
        with transaction(self.factory) as session:
            products = list(session.scalars(select_products_stmt(session, self.competitor_id, options)))
            session.expunge_all()
        self.counters["products_selected"] = len(products)
        self.observer.progress(STEP, 0, len(products))
        if not products:
            return ApiPriceRefreshResult("succeeded", self.snapshot(), [])

        size = int(self.config.batch_size)
        batches = [products[i : i + size] for i in range(0, len(products), size)]
        done = 0
        consecutive_failures = 0
        for batch in batches:
            self.observer.check_stop()
            ok = self._run_batch(batch)
            consecutive_failures = 0 if ok else consecutive_failures + 1
            done += len(batch)
            self.observer.checkpoint(self.snapshot(), 0)
            self.observer.progress(STEP, done, len(products))
            if consecutive_failures >= MAX_CONSECUTIVE_BATCH_FAILURES:
                self.last_error = f"{consecutive_failures} consecutive failed enquiries; last: {self.last_error}"
                break

        if self.counters["priced"] == 0 and self.counters["batches_failed"]:
            status = "failed"
        elif self.counters["batches_failed"] or self.counters["products_failed"] or done < len(products):
            status = "partial"
        else:  # lines the API refused (unknown product...) are answers, stored with their code
            status = "succeeded"
        return ApiPriceRefreshResult(status, self.snapshot(), [p.id for p in products], self.last_error)

    # ------------------------------------------------------------------ batches
    def _pace(self) -> None:
        if self._last_request is not None:
            wait = self.config.request_interval_seconds - (time.monotonic() - self._last_request)
            if wait > 0:
                self.sleep(wait)
        self._last_request = time.monotonic()

    def _ask(self, lines: list[EnquiryLine]) -> EnquiryResult | None:
        self._pace()
        self.counters["requests"] += 1
        try:
            return self.enquire(lines)
        except AntalisApiAuthError:
            raise
        except AntalisApiError as exc:
            self.last_error = str(exc)
            log.warning("Antalis price enquiry of %d line(s) failed: %s", len(lines), exc)
            return None

    def _run_batch(self, batch: list[Product]) -> bool:
        """Prices one batch; False when the enquiry itself failed."""
        lines = [enquiry_line(p, self.config.fallback_unit) for p in batch]
        replies = self._answers(lines)
        if replies is None:
            self.counters["batches_failed"] += 1
            self.counters["products_failed"] += len(batch)
            return False
        observed_at = utcnow()
        lines, replies = self._retry_with_fallback_unit(batch, lines, replies)
        with transaction(self.factory) as session:
            for product, line, reply in zip(batch, lines, replies, strict=True):
                if reply is None:
                    self.counters["products_failed"] += 1
                    self._first_attempts.pop(product.id, None)
                    continue
                session.add(self._observation(product, line, reply.price, reply.enquiry, observed_at))
                if reply.price.ok:
                    self.counters["priced"] += 1
                else:
                    self.counters["api_errors"] += 1
                    self.error_codes[reply.price.error_code] += 1
        return True

    def _retry_with_fallback_unit(
        self, batch: list[Product], lines: list[EnquiryLine], replies: list[Reply | None]
    ) -> tuple[list[EnquiryLine], list[Reply | None]]:
        """The lines and replies once the lines refused for their unit or quantity were asked
        again in the fallback unit, quantity 1 (their first reply is kept for the observation)."""
        lines, replies = list(lines), list(replies)
        retry: dict[int, EnquiryLine] = {}
        for i, (line, reply) in enumerate(zip(lines, replies, strict=True)):
            fallback = EnquiryLine(line.product_id, self.config.fallback_unit, Decimal(1))
            if reply is not None and reply.price.error_code in RETRY_WITH_FALLBACK_UNIT and line != fallback:
                retry[i] = fallback
                self._first_attempts[batch[i].id] = {
                    "order_unit": line.order_unit or None,
                    "quantity": str(line.quantity),
                    "error_code": reply.price.error_code,
                    "raw_line": reply.price.raw,
                }
        if not retry:
            return lines, replies
        self.counters["unit_retries"] += len(retry)
        second = self._answers(list(retry.values()))
        for n, (i, fallback) in enumerate(retry.items()):
            lines[i] = fallback
            replies[i] = second[n] if second is not None else None
        return lines, replies

    def _answers(self, lines: list[EnquiryLine]) -> list[Reply | None] | None:
        """The reply to each line (None for a line the answer lacks); None when the enquiry failed.

        The API rejects a whole enquiry (header error) when some of its lines are wrong, and does
        not always say which: the lines carrying their own error keep that reply and the others
        are asked again without them; when no line is named, the enquiry is asked again in two
        halves. A line rejected alone gets the header error as its reply.
        """
        enquiry = self._ask(lines)
        if enquiry is None:
            return None
        matched = self._match(enquiry, lines)
        if enquiry.error_id in (None, NO_ERROR):
            self._log_unmatched(enquiry, lines, matched)
            return [Reply(price, enquiry) if price is not None else None for price in matched]
        if len(lines) == 1:
            return [Reply(_rejected(lines[0], matched[0], enquiry.error_id), enquiry)]
        self.counters["enquiries_rejected"] += 1
        replies: list[Reply | None] = [
            Reply(price, enquiry) if price is not None and price.error_id != NO_ERROR else None for price in matched
        ]
        unsettled = [i for i, reply in enumerate(replies) if reply is None]
        if not unsettled:
            return replies
        if len(unsettled) < len(lines):  # the wrong lines are named: ask the others without them
            groups = [unsettled]
        else:  # none is named: ask each half
            half = len(lines) // 2
            groups = [unsettled[:half], unsettled[half:]]
        for group in groups:
            again = self._answers([lines[i] for i in group])
            for n, i in enumerate(group):
                replies[i] = again[n] if again is not None else None
        return replies

    def _log_unmatched(self, result: EnquiryResult, lines: list[EnquiryLine], matched: list[LinePrice | None]) -> None:
        unmatched = [line.product_id for line, price in zip(lines, matched, strict=True) if price is None]
        if not unmatched:
            return
        self.counters["missing_in_answer"] += len(unmatched)
        log.warning(
            "%d requested product(s) not found in the answer (e.g. %s); the answer holds %d line(s): %s",
            len(unmatched),
            unmatched[:5],
            len(result.lines),
            [(a.line_nr, a.product_id) for a in result.lines[:5]],
        )
        if "unmatched_sample" not in self.diagnostics:
            self.diagnostics["unmatched_sample"] = {
                "requested": unmatched[:5],
                "answered": [{"line_nr": a.line_nr, "product_id": a.product_id} for a in result.lines[:5]],
                "answer_lines": len(result.lines),
                "header": result.raw_header,
            }

    @staticmethod
    def _match(result: EnquiryResult, lines: list[EnquiryLine]) -> list[LinePrice | None]:
        """The answer of each requested line, by line number (product number as a fallback)."""

        def same(a: str, b: str) -> bool:
            return a.lstrip("0") == b.lstrip("0")

        by_nr = {a.line_nr: a for a in result.lines}
        answers: list[LinePrice | None] = []
        for i, line in enumerate(lines, start=1):
            answer = by_nr.get(i)
            if answer is not None and answer.product_id and not same(answer.product_id, line.product_id):
                answer = None  # never attach the price of another product
            if answer is None:
                answer = next((a for a in result.lines if same(a.product_id, line.product_id)), None)
            answers.append(answer)
        return answers

    def _observation(
        self, product: Product, line: EnquiryLine, answer: LinePrice, result: EnquiryResult, observed_at
    ) -> ApiPriceObservation:
        details: dict[str, Any] = {}
        if answer.availability:
            details["availability"] = answer.availability
        if answer.additional_pricing:
            details["additional_pricing"] = [a.as_dict() for a in answer.additional_pricing]
        if result.additional_pricing:
            details["order_additional_pricing"] = [a.as_dict() for a in result.additional_pricing]
        if answer.order_unit and answer.order_unit != line.order_unit:
            details["answered_order_unit"] = answer.order_unit
        first = self._first_attempts.pop(product.id, None)
        if first is not None:  # asked again with the fallback unit and quantity 1
            details["first_attempt"] = first
        if not answer.ok:  # what the API sent, to understand why there is no price
            details["raw_line"] = answer.raw
            details["raw_header"] = result.raw_header
        currency = (result.currency or "").strip().upper() or None
        return ApiPriceObservation(
            product_id=product.id,
            job_id=self.job_id,
            observed_at=observed_at,
            source=SOURCE,
            requested_unit=line.order_unit or None,
            requested_quantity=line.quantity,
            unit_price=answer.unit_price if answer.ok else None,
            price_quantity=answer.price_qty,
            price_unit=answer.price_unit,
            currency=currency if currency and len(currency) == 3 and currency.isalpha() else None,
            line_amount=answer.material_price,
            line_vat=answer.vat,
            line_total=answer.total_price,
            discount_percent=answer.discount,
            available=answer.available,
            price_valid_until=answer.price_valid_till,
            error_code=answer.error_code,
            error_message=answer.error_label,
            details=details,
        )


def _rejected(line: EnquiryLine, answer: LinePrice | None, header_error: str) -> LinePrice:
    """The answer of a line rejected alone: its own error, else the header's (the API may send
    the line unpriced without error, or no line at all)."""
    if answer is not None and answer.error_id != NO_ERROR:
        return answer
    raw = answer.raw if answer is not None else {}
    return LinePrice(
        line_nr=1,
        product_id=line.product_id,
        order_unit=line.order_unit or None,
        quantity=line.quantity,
        unit_price=None,
        price_qty=None,
        price_unit=None,
        material_price=None,
        vat=None,
        total_price=None,
        discount=None,
        available=None,
        price_valid_till=None,
        error_id=header_error,
        raw=raw,
    )


def make_client(config: ApiPricingConfig) -> AntalisPriceClient:
    creds = credentials(config)
    if creds is None:
        raise ApiPricingError("api_pricing_not_configured", REFUSALS["api_pricing_not_configured"])
    return AntalisPriceClient(
        creds,
        timeout_seconds=config.timeout_seconds,
        max_attempts=config.max_attempts,
        delivery_days=config.delivery_days,
    )


def latest_api_prices(session: Session, product_ids: Sequence[int]) -> dict[int, ApiPriceObservation]:
    """Latest API answer of each product (priced or refused)."""
    if not product_ids:
        return {}
    rows = session.scalars(
        select(ApiPriceObservation)
        .where(ApiPriceObservation.product_id.in_(list(product_ids)))
        .order_by(ApiPriceObservation.product_id, ApiPriceObservation.observed_at.desc(), ApiPriceObservation.id.desc())
        .ext(distinct_on(ApiPriceObservation.product_id))
    )
    return {row.product_id: row for row in rows}

"""Automatic review of matches by TypeSafe's Jev (``jev-latest``), a decision model.

For each match waiting for a human (``needs_review``), Jev receives the competitor product and
its 5 best candidates from the reference catalog (Antalis): the product data (title, brand,
category, description, characteristics, normalized attributes, web price) and what the
matching engine computed (scores, compared measures, features, differences, review flags).
Two questions are asked in one request:

* ``decision`` (Choice): ``candidate_1`` .. ``candidate_5`` (validate that candidate) or
  ``none`` (reject: no equivalent among them);
* ``any_match`` (Noul, the "companion Noul" pattern): is one of the candidates the same product?

The decision is applied only when Jev is certain enough (``threshold``, default 0.75):

* validate candidate k when ``decision = candidate_k`` with probability >= threshold **and**
  ``any_match`` >= threshold;
* reject when ``decision = none`` with probability >= threshold **and** ``any_match`` <= 1 - threshold;
* otherwise the match stays ``needs_review`` for a human, with Jev's suggestion in its history.

Applied decisions are made like a human's (``validate_match`` / ``reject_match``) with
``decided_by = "bot:<model>"``. Every answer, applied or not, is kept as an ``ai_reviewed``
event of the match (probabilities, decision, threshold, model).

API: ``POST https://api.typesafe.ai/v1/systemone`` (Bearer ``TYPESAFE_API_KEY``), see
https://docs.typesafe.ai/api.
"""

from __future__ import annotations

import logging
import os
import time
from collections import Counter
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from typing import Any

import httpx
from sqlalchemy import select, text
from sqlalchemy.orm import Session, sessionmaker

from competitor_catalog.db import repositories as repo
from competitor_catalog.db.models import Category, Competitor, Product, ProductMatch, ProductMatchCandidate
from competitor_catalog.db.session import transaction
from competitor_catalog.logging_setup import register_secret
from competitor_catalog.matching.config import MatchingConfig
from competitor_catalog.matching.service import MatchingError, _event, reject_match, validate_match
from competitor_catalog.services.runs import RunObserver

log = logging.getLogger(__name__)

API_URL = "https://api.typesafe.ai/v1/systemone"
DEFAULT_MODEL = "jev-latest"
BOT_PREFIX = "bot:"
MAX_CANDIDATES = 5
DEFAULT_THRESHOLD = 0.75
PARALLEL_REQUESTS = 4
STEP = "ai_review"
DESCRIPTION_CHARS = 1200
MAX_CHARACTERISTICS = 40

INSTRUCTIONS = (
    "The state describes a product sold by a competitor (competitor_product) and up to five candidate products "
    "from the Antalis catalog (candidates), with what a matching engine computed for each candidate. Which "
    "candidate is the same product as the competitor product, one a buyer could order instead of it: same "
    "product type, same format and dimensions (a few millimetres of difference are fine), same material, "
    "thickness or grammage, colour and specifications? The number of units per pack or the brand may differ. "
    "Choose none when no candidate is that product."
)
ANY_MATCH_INSTRUCTIONS = (
    "Is one of the candidates the same product as the competitor product (same type, format and dimensions, "
    "material, thickness or grammage and specifications; pack size and brand may differ)?"
)
NONE_OPTION = "none"
OUTCOMES = ("validated", "rejected", "suggested_validate", "suggested_reject", "undecided")


class AiReviewError(Exception):
    """The review cannot run or a request failed for good."""

    def __init__(self, code: str, message: str, *, retryable: bool = False):
        super().__init__(message)
        self.code = code
        self.message = message
        self.retryable = retryable


def api_key() -> str | None:
    return (os.environ.get("TYPESAFE_API_KEY") or "").strip() or None


def model_name() -> str:
    return (os.environ.get("TYPESAFE_MODEL") or "").strip() or DEFAULT_MODEL


def bot_name(model: str) -> str:
    return f"{BOT_PREFIX}{model}"


def is_bot(decided_by: str | None) -> bool:
    return bool(decided_by and decided_by.startswith(BOT_PREFIX))


# --------------------------------------------------------------------------- client


class JevClient:
    """Calls the System One endpoint; retries 429 / 529 / 5xx and transport errors."""

    def __init__(
        self,
        key: str,
        *,
        model: str = DEFAULT_MODEL,
        url: str = API_URL,
        timeout_seconds: float = 120.0,
        max_attempts: int = 4,
        retry_pause_seconds: float = 2.0,
        transport: httpx.BaseTransport | None = None,
    ):
        self.model = model
        self.url = url
        self.max_attempts = max(1, max_attempts)
        self.retry_pause_seconds = retry_pause_seconds
        self.requests = 0
        self.input_tokens = 0
        self.output_tokens = 0
        register_secret(key)
        self._client = httpx.Client(
            headers={"Authorization": f"Bearer {key}", "Content-Type": "application/json"},
            timeout=httpx.Timeout(timeout_seconds, connect=15),
            transport=transport,
        )

    def close(self) -> None:
        self._client.close()

    def ask(self, state: Any, questions: dict[str, Any]) -> dict[str, Any]:
        """Returns the ``answers`` map of the response."""
        body = {"model": self.model, "state": state, "questions": questions}
        for attempt in range(1, self.max_attempts + 1):
            try:
                return self._send(body)
            except AiReviewError as exc:
                if not exc.retryable or attempt == self.max_attempts:
                    raise
                pause = self.retry_pause_seconds * 2 ** (attempt - 1)
                log.warning("TypeSafe request failed (%s); retry in %.0f s", exc.message, pause)
                time.sleep(pause)
        raise AiReviewError("typesafe_error", "no attempt made")  # pragma: no cover

    def _send(self, body: dict[str, Any]) -> dict[str, Any]:
        self.requests += 1
        try:
            response = self._client.post(self.url, json=body)
        except httpx.HTTPError as exc:
            raise AiReviewError("typesafe_unreachable", f"{type(exc).__name__}: {exc}", retryable=True) from exc
        if response.status_code == 401:
            raise AiReviewError("typesafe_auth", "TypeSafe refused the API key (check TYPESAFE_API_KEY)")
        if response.status_code in (429, 529) or response.status_code >= 500:
            raise AiReviewError("typesafe_busy", f"HTTP {response.status_code}: {response.text[:200]}", retryable=True)
        if response.status_code >= 400:
            raise AiReviewError("typesafe_request", f"HTTP {response.status_code}: {response.text[:500]}")
        data = response.json()
        usage = data.get("usage") or {}
        self.input_tokens += int(usage.get("input_tokens") or 0)
        self.output_tokens += int(usage.get("output_tokens") or 0)
        answers = data.get("answers")
        if not isinstance(answers, dict):
            raise AiReviewError("typesafe_answer", "unexpected answer: no 'answers' map")
        return answers


# --------------------------------------------------------------------------- what Jev sees


def _characteristics(attributes: list[Any] | None) -> dict[str, Any]:
    result: dict[str, Any] = {}
    for item in attributes or []:
        if not isinstance(item, dict) or item.get("empty"):
            continue
        label = item.get("label") or item.get("name") or item.get("key")
        if label and item.get("value") not in (None, "") and label not in result:
            result[str(label)] = item["value"]
        if len(result) >= MAX_CHARACTERISTICS:
            break
    return result


def _category_path(session: Session, category_id: int | None) -> str | None:
    names: list[str] = []
    seen: set[int] = set()
    while category_id is not None and category_id not in seen and len(names) < 8:
        seen.add(category_id)
        category = session.get(Category, category_id)
        if category is None:
            break
        names.append(category.name)
        category_id = category.parent_id
    return " > ".join(reversed(names)) or None


def _web_prices(session: Session, product_ids: list[int]) -> dict[int, dict[str, Any]]:
    rows = session.execute(
        text(
            "SELECT product_id, price, currency, price_unit, price_unit_quantity, tax_mode, min_quantity "
            "FROM latest_price_observations WHERE product_id = ANY(:ids) "
            "ORDER BY product_id, min_quantity NULLS FIRST, quantity NULLS FIRST, id"
        ),
        {"ids": product_ids},
    ).mappings()
    prices: dict[int, dict[str, Any]] = {}
    for row in rows:
        if row["product_id"] in prices:
            continue
        unit = row["price_unit"]
        quantity = row["price_unit_quantity"]
        per = f"{quantity:f} {unit}" if quantity not in (None, 1) and unit else unit
        prices[row["product_id"]] = {
            "price": f"{row['price']:f} {row['currency']}",
            "per": per,
            "tax": row["tax_mode"],
        }
    return prices


def _product_info(session: Session, product: Product, price: dict[str, Any] | None) -> dict[str, Any]:
    description = product.description or product.long_description
    if description and len(description) > DESCRIPTION_CHARS:
        description = description[:DESCRIPTION_CHARS] + "…"
    info: dict[str, Any] = {
        "reference": product.catalog_reference,
        "title": product.title,
        "brand": product.brand,
        "category": _category_path(session, product.category_id),
        "description": description,
        "attributes": product.normalized_attributes or {},
        "characteristics": _characteristics(product.attributes),
        "web_price": price,
    }
    return {k: v for k, v in info.items() if v not in (None, {}, "")}


def _engine_view(candidate: ProductMatchCandidate) -> dict[str, Any]:
    details = candidate.details or {}
    measures = [
        {k: m.get(k) for k in ("label", "unit", "competitor", "reference", "score") if m.get(k) is not None}
        for m in (details.get("dimensions") or {}).get("measures") or []
        if isinstance(m, dict)
    ]
    view: dict[str, Any] = {
        "rank": candidate.rank,
        "score": float(candidate.score),
        "semantic_score": float(candidate.semantic_score) if candidate.semantic_score is not None else None,
        "lexical_score": float(candidate.lexical_score) if candidate.lexical_score is not None else None,
        "dimension_score": float(candidate.dimension_score) if candidate.dimension_score is not None else None,
        "compared_measures": measures,
        "features": details.get("features") or [],
        "differences": details.get("differences") or [],
        "review_flags": details.get("review_flags") or [],
    }
    return {k: v for k, v in view.items() if v not in (None, [])}


@dataclass
class ReviewRequest:
    match_id: int
    product_id: int
    revision: int
    state: dict[str, Any]
    options: dict[str, int]  # option key -> reference product id
    questions: dict[str, Any]


def build_request(session: Session, match: ProductMatch) -> ReviewRequest | None:
    """What Jev receives for one match; None when it has no candidate to choose from."""
    rejected = {int(i) for i in match.rejected_antalis_product_ids or []}
    candidates = [
        c
        for c in session.scalars(
            select(ProductMatchCandidate)
            .where(ProductMatchCandidate.match_id == match.id, ProductMatchCandidate.excluded.is_(False))
            .order_by(ProductMatchCandidate.rank, ProductMatchCandidate.score.desc())
        )
        if c.antalis_product_id not in rejected
    ][:MAX_CANDIDATES]
    if not candidates:
        return None
    product = session.get(Product, match.product_id)
    ids = [product.id, *(c.antalis_product_id for c in candidates)]
    products = {p.id: p for p in session.scalars(select(Product).where(Product.id.in_(ids)))}
    prices = _web_prices(session, ids)
    competitor = session.get(Competitor, match.competitor_id)
    options: dict[str, int] = {}
    listed = []
    for i, candidate in enumerate(candidates, start=1):
        reference = products.get(candidate.antalis_product_id)
        if reference is None:
            continue
        key = f"candidate_{i}"
        options[key] = reference.id
        listed.append(
            {
                "option": key,
                **_product_info(session, reference, prices.get(reference.id)),
                "matching_engine": _engine_view(candidate),
            }
        )
    if not options:
        return None
    state = {
        "competitor_product": {
            "competitor": competitor.name if competitor else None,
            **_product_info(session, product, prices.get(product.id)),
        },
        "candidates": listed,
        "matching_engine_decision": {
            "status": match.status,
            "best_score": float(match.score) if match.score is not None else None,
            "gap_to_second": float(match.score_gap) if match.score_gap is not None else None,
            "reasons": [r.get("message") for r in match.decision_reasons or [] if isinstance(r, dict)],
        },
    }
    criteria = {
        key: f"Candidate {i}: {entry.get('title') or entry.get('reference')} is the same product"
        for i, (key, entry) in enumerate(zip(options, listed, strict=True), start=1)
    }
    criteria[NONE_OPTION] = "None of the candidates is the same product"
    questions = {
        "decision": {"type": "choice", "instructions": INSTRUCTIONS, "criteria": criteria},
        "any_match": {"type": "noul", "instructions": ANY_MATCH_INSTRUCTIONS},
    }
    return ReviewRequest(match.id, match.product_id, match.revision or 0, state, options, questions)


# --------------------------------------------------------------------------- decision


@dataclass
class Verdict:
    action: str  # validate | reject | undecided
    choice: str | None
    probability: float | None  # of the chosen option
    any_match: float | None
    antalis_product_id: int | None = None
    reason: str = ""


def decide(answers: dict[str, Any], options: dict[str, int], threshold: float) -> Verdict:
    decision = answers.get("decision") or {}
    probabilities = decision.get("probabilities") or {}
    choice = decision.get("choice")
    probability = probabilities.get(choice) if choice else None
    noul = (answers.get("any_match") or {}).get("noul")
    if choice is None or probability is None or noul is None:
        return Verdict("undecided", choice, probability, noul, reason="incomplete answer")
    summary = f"Jev chose {choice} (p={probability:.2f}), same product among candidates p={noul:.2f}"
    if choice in options and probability >= threshold and noul >= threshold:
        return Verdict("validate", choice, probability, noul, options[choice], summary)
    if choice == NONE_OPTION and probability >= threshold and noul <= 1 - threshold:
        return Verdict("reject", choice, probability, noul, reason=summary)
    return Verdict("undecided", choice, probability, noul, options.get(choice), f"{summary}: below {threshold:.2f}")


# --------------------------------------------------------------------------- run


@dataclass
class AiReviewOptions:
    product_ids: list[int] = field(default_factory=list)  # competitor products; default: the whole queue
    category_id: int | None = None
    limit: int | None = None
    threshold: float = DEFAULT_THRESHOLD
    dry_run: bool = False  # ask and record the suggestions, decide nothing

    def __post_init__(self) -> None:
        if not 0.5 <= float(self.threshold) <= 1:
            raise ValueError("threshold must be between 0.5 and 1")
        if self.limit is not None and int(self.limit) < 1:
            raise ValueError("limit must be at least 1")
        if not all(isinstance(i, int) and not isinstance(i, bool) for i in self.product_ids):
            raise ValueError("product_ids must be integers")


@dataclass
class AiReviewResult:
    status: str
    counters: dict[str, Any]
    error: str | None = None


def select_matches(session: Session, competitor_id: int, options: AiReviewOptions) -> list[int]:
    """Product ids of the matches to review (``needs_review`` only), best score first."""
    stmt = select(ProductMatch.product_id).where(
        ProductMatch.competitor_id == competitor_id, ProductMatch.status == "needs_review"
    )
    if options.product_ids:
        stmt = stmt.where(ProductMatch.product_id.in_(options.product_ids))
    if options.category_id is not None:
        stmt = stmt.where(ProductMatch.product_id.in_(repo.category_scope_product_ids([options.category_id])))
    stmt = stmt.order_by(ProductMatch.score.desc().nulls_last(), ProductMatch.id)
    if options.limit:
        stmt = stmt.limit(options.limit)
    return list(session.scalars(stmt))


Ask = Callable[[Any, dict[str, Any]], dict[str, Any]]


class AiReviewRun:
    def __init__(
        self,
        factory: sessionmaker[Session],
        competitor_id: int,
        config: MatchingConfig,
        ask: Ask,
        observer: RunObserver | None = None,
        *,
        model: str = DEFAULT_MODEL,
        job_id: int | None = None,
        parallel: int = PARALLEL_REQUESTS,
    ):
        self.factory = factory
        self.competitor_id = competitor_id
        self.config = config
        self.ask = ask
        self.observer = observer or RunObserver()
        self.model = model
        self.job_id = job_id
        self.parallel = max(1, parallel)
        self.counters: Counter[str] = Counter()

    def run(self, options: AiReviewOptions | None = None) -> AiReviewResult:
        options = options or AiReviewOptions()
        with transaction(self.factory) as session:
            product_ids = select_matches(session, self.competitor_id, options)
        self.counters["selected"] = len(product_ids)
        self.observer.progress(STEP, 0, len(product_ids))
        done = 0
        last_error: str | None = None
        for start in range(0, len(product_ids), self.parallel):
            self.observer.check_stop()
            chunk = product_ids[start : start + self.parallel]
            requests: list[ReviewRequest] = []
            with transaction(self.factory) as session:
                for product_id in chunk:
                    match = session.scalar(select(ProductMatch).where(ProductMatch.product_id == product_id))
                    request = build_request(session, match) if match is not None else None
                    if request is None:
                        self.counters["skipped_no_candidate"] += 1
                    else:
                        requests.append(request)
            with ThreadPoolExecutor(max_workers=self.parallel) as pool:
                futures = [(r, pool.submit(self.ask, r.state, r.questions)) for r in requests]
                for request, future in futures:
                    try:
                        answers = future.result()
                    except AiReviewError as exc:
                        if exc.code == "typesafe_auth":
                            raise
                        last_error = exc.message
                        self.counters["failed"] += 1
                        log.warning("Jev review of product %s failed: %s", request.product_id, exc.message)
                        continue
                    self._apply(request, answers, options)
            done += len(chunk)
            self.observer.checkpoint(dict(self.counters), 0)
            self.observer.progress(STEP, done, len(product_ids))
        answered = sum(n for k, n in self.counters.items() if k in OUTCOMES)
        if self.counters["failed"] and not answered:
            status = "failed"
        elif self.counters["failed"]:
            status = "partial"
        else:
            status = "succeeded"
        return AiReviewResult(status, dict(self.counters), last_error)

    def _apply(self, request: ReviewRequest, answers: dict[str, Any], options: AiReviewOptions) -> None:
        verdict = decide(answers, request.options, options.threshold)
        actor = bot_name(self.model)
        with transaction(self.factory) as session:
            match = session.get(ProductMatch, request.match_id, with_for_update=True)
            if match is None or match.status != "needs_review" or (match.revision or 0) != request.revision:
                self.counters["skipped_changed"] += 1  # decided or recomputed meanwhile: Jev's view is stale
                return
            applied = False
            if verdict.action != "undecided" and not options.dry_run:
                try:
                    if verdict.action == "validate":
                        validate_match(
                            session,
                            request.product_id,
                            self.config,
                            antalis_product_id=verdict.antalis_product_id,
                            decided_by=actor,
                            comment=verdict.reason,
                        )
                    else:
                        reject_match(session, request.product_id, self.config, decided_by=actor, comment=verdict.reason)
                    applied = True
                except MatchingError as exc:
                    verdict.reason += f" (not applied: {exc.message})"
            # validated / rejected: applied; suggested_validate / suggested_reject: certain enough but
            # not applied (dry run, or refused); undecided: left to a human
            if applied:
                outcome = "validated" if verdict.action == "validate" else "rejected"
            elif verdict.action != "undecided":
                outcome = f"suggested_{verdict.action}"
            else:
                outcome = "undecided"
            self.counters[outcome] += 1
            _event(
                session,
                match,
                "ai_reviewed",
                from_status="needs_review",
                from_antalis=match.proposed_antalis_product_id,
                actor=actor,
                reason=verdict.reason,
                job_id=self.job_id,
                data={
                    "model": self.model,
                    "threshold": options.threshold,
                    "dry_run": options.dry_run,
                    "outcome": outcome,
                    "action": verdict.action,
                    "choice": verdict.choice,
                    "probability": verdict.probability,
                    "any_match": verdict.any_match,
                    "suggested_antalis_product_id": verdict.antalis_product_id,
                    "options": request.options,
                    "answers": answers,
                },
            )


def review_options_count(session: Session, competitor_id: int, options: dict[str, Any]) -> int:
    allowed = AiReviewOptions.__dataclass_fields__
    try:
        built = AiReviewOptions(**{k: v for k, v in options.items() if k in allowed})
    except (TypeError, ValueError):
        return 0
    return len(select_matches(session, competitor_id, built))

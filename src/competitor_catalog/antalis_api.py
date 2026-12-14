"""Client of the Antalis "Stock and Price Enquiry" web service (customer-specific prices).

Antalis sells to us at negotiated prices that can differ from the public e-shop prices the
scraper reads. This web service returns, for many products in one call, the price of our
customer account (``unitPrice`` per ``priceQty`` ``priceUnit``), the discount applied to the
list price and the stock availability.

Protocol (doc "AntalisStockAndPriceEnquiry V1.4/V1.5", see docs/antalis-api.md): SOAP 1.1,
RPC/encoded, operation ``stockPriceCheck``, HTTPS with Basic authentication (user
``FR_<customer number>_<user code>`` and the Antalink password). One request holds one header
(``InputParameters``) and N detail rows (``InputDetailRow``: line number, Antalis product
number, order unit, quantity, requested delivery date); the response repeats each row with its
price, the availability on the requested delivery date and a per-line ``errorID`` (``0000`` = no
error).

Credentials are read from the environment only (``ANTALIS_API_USER``, ``ANTALIS_API_PASSWORD``,
optional ``ANTALIS_API_CUSTOMER_ID``, ``ANTALIS_API_DELIVERY_ADDRESS_ID`` and ``ANTALIS_API_URL``)
and never logged.
"""

from __future__ import annotations

import logging
import os
import re
import time
from collections.abc import Sequence
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta
from decimal import Decimal, InvalidOperation
from typing import Any
from xml.sax.saxutils import escape

import httpx
from lxml import etree

log = logging.getLogger(__name__)

PROD_URL = (
    "https://etrade.antalis-commerce.com:1001/localhost/ProdSecureStockAndPriceCheck/SOAPServiceInstance/Services/"
    "customerStockAndPriceService/customerStockAndPricePortType/customerStockAndPricePortType"
)
TEST_URL = PROD_URL.replace(":1001/", ":1000/")
OPERATION_NS = "urn:Services.customerStockAndPriceService.customerStockAndPricePortType.customerStockAndPricePortType"
CLASSES_NS = "urn:Services.customerStockAndPriceService.Classes"

ERROR_LABELS = {
    "0000": "no error",
    "0001": "error found",
    "0004": "unknown product",
    "0005": "unknown order unit",
    "0013": "illegal quantity",
    "0016": "product not available",
    "0088": "an Antalink profile is required",
    "0090": "Antalis back-end down",
}
NO_ERROR = "0000"
NO_PRICE = "no_price"  # stored error code: the API answered without error but with no price (0)
REJECTED = "0001"  # header: the enquiry is rejected (some of its lines are wrong)
UNKNOWN_UNIT = "0005"
ILLEGAL_QUANTITY = "0013"
BACKEND_DOWN = "0090"
# Additional pricing codes of France (doc table "Additional pricing").
ADDITIONAL_PRICING_LABELS = {
    "ZRIP": "Ripeur",
    "ZLNK": "Prix de vente spécial",
    "OUTS": "Frais d'expédition",
    "ZSOC": "Commande < franco",
    "ZREO": "Ouverture de rame",
    "ZANT": "Remise E-Commerce",
}
MAX_LINES_PER_REQUEST = 999  # lineNr is a 3-digit number


class AntalisApiError(Exception):
    """The enquiry failed as a whole (transport, HTTP status, SOAP fault, unreadable answer)."""

    def __init__(self, message: str, *, status_code: int | None = None, retryable: bool = True):
        super().__init__(message)
        self.status_code = status_code
        self.retryable = retryable


class AntalisApiAuthError(AntalisApiError):
    """401/403: wrong credentials or account not allowed; retrying cannot help."""

    def __init__(self, message: str, *, status_code: int | None = None):
        super().__init__(message, status_code=status_code, retryable=False)


class AntalisApiNotConfigured(RuntimeError):
    pass


@dataclass(frozen=True)
class AntalisApiCredentials:
    user: str
    password: str
    customer_id: str
    url: str = PROD_URL
    # Antalis id of the delivery point (doc: optional, often the customer number for a customer
    # with a single address). Empty = not sent.
    delivery_address_id: str = ""

    @classmethod
    def from_env(cls, default_url: str | None = None) -> AntalisApiCredentials | None:
        """None when the user or password is not set."""
        user = (os.environ.get("ANTALIS_API_USER") or "").strip()
        password = os.environ.get("ANTALIS_API_PASSWORD") or ""
        if not user or not password:
            return None
        customer = (os.environ.get("ANTALIS_API_CUSTOMER_ID") or "").strip() or customer_id_from_user(user)
        if not customer:
            raise AntalisApiNotConfigured(
                "ANTALIS_API_CUSTOMER_ID is not set and cannot be read from ANTALIS_API_USER (CC_<customer>_<user>)"
            )
        url = (os.environ.get("ANTALIS_API_URL") or "").strip() or default_url or PROD_URL
        address = (os.environ.get("ANTALIS_API_DELIVERY_ADDRESS_ID") or "").strip()
        return cls(user=user, password=password, customer_id=customer, url=url, delivery_address_id=address)

    def __repr__(self) -> str:  # never print the password
        return (
            f"AntalisApiCredentials(user={self.user!r}, customer_id={self.customer_id!r}, url={self.url!r}, "
            f"delivery_address_id={self.delivery_address_id!r})"
        )


def customer_id_from_user(user: str) -> str | None:
    """``FR_1469349_occipack`` -> ``1469349`` (the Antalink user name embeds the customer number)."""
    match = re.fullmatch(r"[A-Za-z]{2}_(\d+)_.+", user)
    return match.group(1) if match else None


@dataclass(frozen=True)
class EnquiryLine:
    product_id: str  # Antalis product number (the e-shop SKU, e.g. 402704)
    order_unit: str = ""  # ZSH, ST, ROL, KAR, ZBX...; empty = the product's sales unit
    quantity: Decimal = Decimal(1)


@dataclass
class AdditionalPrice:
    code: str
    label: str | None
    rate: Decimal | None
    rate_currency: str | None
    price_qty: Decimal | None
    price_unit: str | None
    total_price: Decimal | None

    def as_dict(self) -> dict[str, Any]:
        return {
            "code": self.code,
            "label": self.label,
            "rate": _str(self.rate),
            "rate_currency": self.rate_currency,
            "price_qty": _str(self.price_qty),
            "price_unit": self.price_unit,
            "total_price": _str(self.total_price),
        }


@dataclass
class LinePrice:
    """One answered detail row."""

    line_nr: int
    product_id: str
    order_unit: str | None
    quantity: Decimal | None
    unit_price: Decimal | None
    price_qty: Decimal | None  # the unit price is for this many price units (1, 100, 1000...)
    price_unit: str | None
    material_price: Decimal | None  # line total excl. VAT for the requested quantity
    vat: Decimal | None
    total_price: Decimal | None  # line total incl. VAT
    discount: Decimal | None  # percentage applied to the list price
    available: str | None  # Y / N / P (partial)
    price_valid_till: datetime | None
    error_id: str
    availability: list[dict[str, Any]] = field(default_factory=list)
    additional_pricing: list[AdditionalPrice] = field(default_factory=list)
    raw: dict[str, str | None] = field(default_factory=dict)  # every simple field of the answered row, as sent

    @property
    def ok(self) -> bool:
        """Priced: no error and a positive price. A zero price (with priceQty 0 and no unit, as
        the API answers products it does not price for the account) is no price at all."""
        return self.error_id == NO_ERROR and self.unit_price is not None and self.unit_price > 0

    @property
    def error_code(self) -> str | None:
        """None when priced, else the API error code, or ``no_price`` for an error-free row without price."""
        if self.ok:
            return None
        return self.error_id if self.error_id != NO_ERROR else NO_PRICE

    @property
    def error_label(self) -> str | None:
        if self.ok:
            return None
        if self.error_id == NO_ERROR:
            return "no price in the answer" if self.unit_price is None else "no price returned (unit price 0)"
        return ERROR_LABELS.get(self.error_id, f"error {self.error_id}")


@dataclass
class EnquiryResult:
    currency: str | None
    error_id: str | None  # header error (0000 = none)
    lines: list[LinePrice]
    additional_pricing: list[AdditionalPrice] = field(default_factory=list)  # header level (lineNr 000)
    raw_header: dict[str, str | None] = field(default_factory=dict)  # simple header fields, as sent


# --------------------------------------------------------------------------- request


def next_delivery_date(days: int = 1, today: date | None = None) -> date:
    """The requested delivery date: ``days`` working days after today (Saturday and Sunday are
    skipped). The API answers the availability (Y/N/P) for that date."""
    day = today or date.today()
    remaining = max(0, int(days))
    while remaining > 0 or day.weekday() >= 5:
        day += timedelta(days=1)
        if day.weekday() < 5:
            remaining -= 1
    return day


def build_envelope(
    credentials: AntalisApiCredentials, lines: Sequence[EnquiryLine], *, delivery_date: date | None = None
) -> bytes:
    """SOAP 1.1 RPC/encoded request of the WSDL (operation ``stockPriceCheck``). ``delivery_date``
    (optional in the doc) is sent on every line: the availability is given for that date."""
    if not lines:
        raise ValueError("an enquiry needs at least one line")
    if len(lines) > MAX_LINES_PER_REQUEST:
        raise ValueError(f"at most {MAX_LINES_PER_REQUEST} lines per enquiry")

    def el(name: str, value: Any, xsd_type: str = "string") -> str:
        return f'<{name} xsi:type="xsd:{xsd_type}">{escape(str(value))}</{name}>'

    rows = "".join(
        '<item xsi:type="stns1:InputDetailRow">'
        + el("lineNr", i, "integer")
        + el("productID", line.product_id)
        + el("orderUnit", line.order_unit or "")
        + el("quantity", _plain(line.quantity), "float")
        + (el("deliveryDate", f"{delivery_date.isoformat()}T00:00:00", "dateTime") if delivery_date else "")
        + "</item>"
        for i, line in enumerate(lines, start=1)
    )
    body = (
        '<?xml version="1.0" encoding="UTF-8"?>'
        '<soapenv:Envelope xmlns:soapenv="http://schemas.xmlsoap.org/soap/envelope/" '
        'xmlns:xsi="http://www.w3.org/2001/XMLSchema-instance" xmlns:xsd="http://www.w3.org/2001/XMLSchema" '
        'xmlns:soapenc="http://schemas.xmlsoap.org/soap/encoding/" '
        f'xmlns:stns1="{CLASSES_NS}">'
        '<soapenv:Body soapenv:encodingStyle="http://schemas.xmlsoap.org/soap/encoding/">'
        f'<ns:stockPriceCheck xmlns:ns="{OPERATION_NS}">'
        '<stockPriceInput xsi:type="stns1:InputParameters">'
        + el("enquiryType", "S+P")
        + el("userCode", credentials.user)
        + el("customerID", credentials.customer_id)
        + el("AntalisDeliveryAddressID", credentials.delivery_address_id)
        + el("orderType", "N")
        + f'<detailRow xsi:type="soapenc:Array" soapenc:arrayType="stns1:InputDetailRow[{len(lines)}]">'
        + rows
        + "</detailRow></stockPriceInput></ns:stockPriceCheck></soapenv:Body></soapenv:Envelope>"
    )
    return body.encode("utf-8")


# --------------------------------------------------------------------------- response


def parse_response(content: bytes) -> EnquiryResult:
    """Reads a ``stockPriceCheck`` answer. Namespace prefixes are ignored (elements are matched
    by local name) and SOAP-encoding multi-references (``href="#id"``) are resolved."""
    try:
        root = etree.fromstring(content, parser=etree.XMLParser(resolve_entities=False, no_network=True))
    except etree.XMLSyntaxError as exc:
        raise AntalisApiError(f"unreadable answer (not XML): {exc}") from exc
    ids = {node.get("id"): node for node in root.iter() if isinstance(node.tag, str) and node.get("id")}

    def deref(node: etree._Element) -> etree._Element:
        href = node.get("href")
        if href and href.startswith("#") and href[1:] in ids:
            return ids[href[1:]]
        return node

    fault = _find(root, "Fault")
    if fault is not None:
        message = _text(_find(fault, "faultstring")) or _text(_find(fault, "faultcode")) or "SOAP fault"
        raise AntalisApiError(f"SOAP fault: {message}", retryable=False)
    output = _find(root, "stockPriceOutput")
    if output is None:
        response = _find(root, "stockPriceCheckResponse")
        output = _children(response)[0] if response is not None and _children(response) else None
    if output is None:
        raise AntalisApiError("unexpected answer: no stockPriceOutput element")
    output = deref(output)

    header_additional: list[AdditionalPrice] = []
    per_line_additional: dict[int, list[AdditionalPrice]] = {}
    for item in _items(_child(output, "additionalPricing"), deref):
        price = _additional(item)
        if price is None:
            continue
        line_nr = _int(_text(_child(item, "lineNr")))
        if line_nr:
            per_line_additional.setdefault(line_nr, []).append(price)
        else:
            header_additional.append(price)

    lines: list[LinePrice] = []
    for item in _items(_child(output, "detailRow"), deref):
        line_nr = _int(_text(_child(item, "lineNr"))) or len(lines) + 1
        availability = [
            {
                "available_qty": _str(_dec(_text(_child(a, "availableQty")))),
                "available_date": _iso(_date(_text(_child(a, "availableDate")))),
            }
            for a in _items(_child(item, "availabilityLine"), deref)
        ]
        additional = [p for a in _items(_child(item, "additionalPricing"), deref) if (p := _additional(a))]
        lines.append(
            LinePrice(
                line_nr=line_nr,
                product_id=(_text(_child(item, "productID")) or "").strip(),
                order_unit=_text(_child(item, "orderUnit")),
                quantity=_dec(_text(_child(item, "quantity"))),
                unit_price=_dec(_text(_child(item, "unitPrice"))),
                price_qty=_dec(_text(_child(item, "priceQty"))),
                price_unit=_text(_child(item, "priceUnit")),
                material_price=_dec(_text(_child(item, "materialPrice"))),
                vat=_dec(_text(_child(item, "VAT"))),
                total_price=_dec(_text(_child(item, "totalPrice"))),
                discount=_dec(_text(_child(item, "discount"))),
                available=_text(_child(item, "available")),
                price_valid_till=_date(_text(_child(item, "priceValidTill"))),
                error_id=(_text(_child(item, "errorID")) or NO_ERROR).strip().zfill(4),
                availability=availability,
                additional_pricing=additional + per_line_additional.get(line_nr, []),
                raw=_leaves(item),
            )
        )
    header_error = _text(_child(output, "errorID"))
    return EnquiryResult(
        currency=_text(_child(output, "currency")),
        error_id=header_error.strip().zfill(4) if header_error else None,
        lines=lines,
        additional_pricing=header_additional,
        raw_header=_leaves(output),
    )


def _local(tag: Any) -> str | None:
    return etree.QName(tag).localname if isinstance(tag, str) else None


def _find(node: etree._Element, name: str) -> etree._Element | None:
    return next((n for n in node.iter() if _local(n.tag) == name), None)


def _children(node: etree._Element | None) -> list[etree._Element]:
    return [] if node is None else [c for c in node if isinstance(c.tag, str)]


def _child(node: etree._Element | None, name: str) -> etree._Element | None:
    return next((c for c in _children(node) if _local(c.tag) == name), None)


def _items(array: etree._Element | None, deref) -> list[etree._Element]:
    if array is None:
        return []
    return [deref(c) for c in _children(deref(array))]


def _leaves(node: etree._Element) -> dict[str, str | None]:
    """Simple (childless) fields of a row by local name, raw text: kept for diagnosis."""
    return {_local(c.tag): (c.text or "").strip() or None for c in _children(node) if not _children(c)}


def _text(node: etree._Element | None) -> str | None:
    if node is None or node.get("{http://www.w3.org/2001/XMLSchema-instance}nil") in ("true", "1"):
        return None
    value = (node.text or "").strip()
    return value or None


def _dec(value: str | None) -> Decimal | None:
    if value is None:
        return None
    try:
        number = Decimal(value.replace(",", "."))
    except InvalidOperation:
        return None
    return number if number.is_finite() else None


def _int(value: str | None) -> int | None:
    number = _dec(value)
    return int(number) if number is not None else None


def _date(value: str | None) -> datetime | None:
    if not value:
        return None
    try:
        return datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None


def _iso(value: datetime | None) -> str | None:
    return value.isoformat() if value else None


def _str(value: Decimal | None) -> str | None:
    return None if value is None else _plain(value)


def _plain(value: Decimal) -> str:
    text = format(value, "f")
    return text.rstrip("0").rstrip(".") if "." in text else text


def _additional(item: etree._Element) -> AdditionalPrice | None:
    code = _text(_child(item, "priceCode"))
    if not code:  # the doc: "consider records only if the field priceCode contains a value"
        return None
    return AdditionalPrice(
        code=code,
        label=ADDITIONAL_PRICING_LABELS.get(code),
        rate=_dec(_text(_child(item, "rate"))),
        rate_currency=_text(_child(item, "rateCurrency")),
        price_qty=_dec(_text(_child(item, "priceQty"))),
        price_unit=_text(_child(item, "priceUnit")),
        total_price=_dec(_text(_child(item, "totalPrice"))),
    )


# --------------------------------------------------------------------------- transport


class AntalisPriceClient:
    """Sends enquiries; retries transport errors and 5xx with a growing pause."""

    def __init__(
        self,
        credentials: AntalisApiCredentials,
        *,
        timeout_seconds: float = 120.0,
        connect_timeout_seconds: float = 15.0,
        max_attempts: int = 3,
        retry_pause_seconds: float = 5.0,
        delivery_days: int | None = 1,
        transport: httpx.BaseTransport | None = None,
    ):
        self.credentials = credentials
        self.delivery_days = delivery_days  # None: no delivery date sent
        self.max_attempts = max(1, max_attempts)
        self.retry_pause_seconds = retry_pause_seconds
        self.requests = 0
        self._client = httpx.Client(
            auth=(credentials.user, credentials.password),
            timeout=httpx.Timeout(timeout_seconds, connect=connect_timeout_seconds),
            headers={"Content-Type": "text/xml; charset=utf-8", "SOAPAction": '""'},
            transport=transport,
        )

    def close(self) -> None:
        self._client.close()

    def enquire(self, lines: Sequence[EnquiryLine]) -> EnquiryResult:
        delivery = next_delivery_date(self.delivery_days) if self.delivery_days is not None else None
        body = build_envelope(self.credentials, lines, delivery_date=delivery)
        last: AntalisApiError | None = None
        for attempt in range(1, self.max_attempts + 1):
            try:
                return self._send(body)
            except AntalisApiError as exc:
                last = exc
                if not exc.retryable or attempt == self.max_attempts:
                    raise
                pause = self.retry_pause_seconds * attempt
                log.warning("Antalis price API attempt %d failed (%s); retry in %.0f s", attempt, exc, pause)
                time.sleep(pause)
        raise last or AntalisApiError("no attempt made")  # pragma: no cover

    def _send(self, body: bytes) -> EnquiryResult:
        self.requests += 1
        try:
            response = self._client.post(self.credentials.url, content=body)
        except httpx.HTTPError as exc:
            raise AntalisApiError(f"{type(exc).__name__}: {exc or 'no detail'}") from exc
        if response.status_code in (401, 403):
            raise AntalisApiAuthError(
                f"HTTP {response.status_code}: credentials refused (check ANTALIS_API_USER / ANTALIS_API_PASSWORD)",
                status_code=response.status_code,
            )
        if response.status_code >= 400 and b"Fault" not in response.content:
            raise AntalisApiError(
                f"HTTP {response.status_code}: {response.text[:300]}",
                status_code=response.status_code,
                retryable=response.status_code >= 500 or response.status_code == 429,
            )
        result = parse_response(response.content)
        if result.error_id == BACKEND_DOWN:
            raise AntalisApiError("Antalis back-end down (error 0090)")
        return result

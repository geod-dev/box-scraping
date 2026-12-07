"""Antalis pricing API client: SOAP request, answer parsing, transport errors (no network)."""

from __future__ import annotations

from datetime import date
from decimal import Decimal

import httpx
import pytest
from lxml import etree

from competitor_catalog.antalis_api import (
    AntalisApiAuthError,
    AntalisApiCredentials,
    AntalisApiError,
    AntalisPriceClient,
    EnquiryLine,
    build_envelope,
    customer_id_from_user,
    next_delivery_date,
    parse_response,
)
from tests.conftest import FIXTURES

CREDS = AntalisApiCredentials(user="FR_123456_test", password="secret", customer_id="123456", url="https://api.test/x")
OK = (FIXTURES / "antalis_api" / "response_ok.xml").read_bytes()


def test_customer_id_from_user():
    assert customer_id_from_user("FR_1469349_occipack") == "1469349"
    assert customer_id_from_user("CH_123456_Mark") == "123456"
    assert customer_id_from_user("occipack") is None


def test_credentials_from_env(monkeypatch):
    monkeypatch.delenv("ANTALIS_API_CUSTOMER_ID", raising=False)
    monkeypatch.delenv("ANTALIS_API_URL", raising=False)
    monkeypatch.setenv("ANTALIS_API_USER", "FR_42_me")
    monkeypatch.setenv("ANTALIS_API_PASSWORD", "pw")
    creds = AntalisApiCredentials.from_env(default_url="https://config/url")
    assert (creds.customer_id, creds.url) == ("42", "https://config/url")
    assert "pw" not in repr(creds)
    monkeypatch.setenv("ANTALIS_API_PASSWORD", "")
    assert AntalisApiCredentials.from_env() is None


def test_envelope_has_header_and_one_row_per_line():
    body = build_envelope(CREDS, [EnquiryLine("402704", "ZBX", Decimal("1.0")), EnquiryLine("4<00", "", Decimal(5))])
    root = etree.fromstring(body)
    local = [etree.QName(e).localname for e in root.iter() if isinstance(e.tag, str)]
    assert local.count("item") == 2
    texts = {etree.QName(e).localname: e.text for e in root.iter() if isinstance(e.tag, str)}
    assert texts["userCode"] == "FR_123456_test"
    assert texts["customerID"] == "123456"
    assert texts["enquiryType"] == "S+P"
    rows = [e for e in root.iter() if isinstance(e.tag, str) and etree.QName(e).localname == "item"]
    assert [r.findtext("productID") for r in rows] == ["402704", "4<00"]  # escaped in the XML, read back
    assert [r.findtext("quantity") for r in rows] == ["1", "5"]
    assert [r.findtext("lineNr") for r in rows] == ["1", "2"]
    assert b"stns1:InputDetailRow[2]" in body
    assert texts["AntalisDeliveryAddressID"] is None  # optional: sent empty
    assert [r.findtext("deliveryDate") for r in rows] == [None, None]


def test_envelope_delivery_date_and_address():
    creds = AntalisApiCredentials("FR_123456_test", "secret", "123456", delivery_address_id="654321")
    body = build_envelope(creds, [EnquiryLine("402704", "ZBX")], delivery_date=date(2026, 12, 8))
    root = etree.fromstring(body)
    texts = {etree.QName(e).localname: e.text for e in root.iter() if isinstance(e.tag, str)}
    assert texts["AntalisDeliveryAddressID"] == "654321"
    assert texts["deliveryDate"] == "2026-12-08T00:00:00"


def test_next_delivery_date_skips_weekends():
    friday, saturday = date(2026, 12, 4), date(2026, 12, 5)
    assert next_delivery_date(1, today=date(2026, 12, 7)) == date(2026, 12, 8)  # Monday -> Tuesday
    assert next_delivery_date(1, today=friday) == date(2026, 12, 7)  # -> Monday
    assert next_delivery_date(1, today=saturday) == date(2026, 12, 7)  # -> Monday
    assert next_delivery_date(0, today=saturday) == date(2026, 12, 7)
    assert next_delivery_date(0, today=friday) == friday


def test_client_sends_the_next_working_day():
    seen = []

    def handler(request):
        seen.append(request.content)
        return httpx.Response(200, content=OK)

    client = AntalisPriceClient(CREDS, transport=httpx.MockTransport(handler), delivery_days=1)
    client.enquire([EnquiryLine("1")])
    assert f"{next_delivery_date(1).isoformat()}T00:00:00".encode() in seen[0]
    client = AntalisPriceClient(CREDS, transport=httpx.MockTransport(handler), delivery_days=None)
    client.enquire([EnquiryLine("1")])
    assert b"deliveryDate" not in seen[1]


def test_envelope_limits():
    with pytest.raises(ValueError):
        build_envelope(CREDS, [])


def test_parse_priced_and_refused_lines():
    result = parse_response(OK)
    assert result.currency == "EUR" and result.error_id == "0000"
    assert [a.code for a in result.additional_pricing] == ["ZSOC"]  # header-level, empty priceCode ignored
    first, unit_error, unknown = result.lines
    assert first.ok
    assert (first.unit_price, first.price_qty, first.price_unit) == (Decimal("92.35"), Decimal(1000), "ZSH")
    assert first.material_price == Decimal("230.88")
    assert (first.vat, first.total_price) == (Decimal("46.18"), Decimal("277.06"))
    assert first.discount == Decimal(9) and first.available == "P"
    assert first.price_valid_till.year == 2026
    assert first.availability == [
        {"available_qty": "2000", "available_date": "2026-11-25T00:00:00"},
        {"available_qty": "500", "available_date": "2026-12-02T00:00:00"},
    ]
    assert first.additional_pricing[0].label == "Ouverture de rame"
    assert not unit_error.ok and unit_error.error_id == "0005" and unit_error.error_label == "unknown order unit"
    assert unit_error.error_code == "0005" and first.error_code is None
    assert first.raw["unitPrice"] == "92.35" and result.raw_header["currency"] == "EUR"
    assert "detailRow" not in result.raw_header  # arrays are not raw leaves
    assert unknown.error_label == "unknown product" and unknown.unit_price is None


def test_zero_price_without_error_is_no_price():
    """The real API answers 0 (priceQty 0, no unit, no errorID) for products it does not price."""
    xml = b"""<Envelope><Body><stockPriceCheckResponse><stockPriceOutput><detailRow><item>
<lineNr>1</lineNr><productID>402704</productID><orderUnit>ZBX</orderUnit><quantity>1</quantity>
<unitPrice>0</unitPrice><priceQty>0</priceQty><priceUnit/><materialPrice>0</materialPrice>
</item></detailRow></stockPriceOutput></stockPriceCheckResponse></Body></Envelope>"""
    line = parse_response(xml).lines[0]
    assert not line.ok
    assert line.error_code == "no_price" and line.error_label == "no price returned (unit price 0)"
    assert line.raw["priceQty"] == "0" and line.raw["priceUnit"] is None


def test_parse_multi_reference_encoding():
    """SOAP encoding may serialize array items as references (href="#id")."""
    xml = b"""<?xml version="1.0"?>
<soap:Envelope xmlns:soap="http://schemas.xmlsoap.org/soap/envelope/"><soap:Body>
<m:stockPriceCheckResponse xmlns:m="urn:x"><stockPriceOutput href="#out"/></m:stockPriceCheckResponse>
<multiRef id="out"><currency>EUR</currency><errorID>0</errorID><detailRow><item href="#r1"/></detailRow></multiRef>
<multiRef id="r1"><lineNr>1</lineNr><productID>12</productID><unitPrice>3,5</unitPrice><priceQty>1</priceQty>
<priceUnit>ST</priceUnit><errorID>0000</errorID></multiRef>
</soap:Body></soap:Envelope>"""
    result = parse_response(xml)
    assert result.error_id == "0000"
    assert result.lines[0].unit_price == Decimal("3.5") and result.lines[0].ok


def test_parse_fault_and_garbage():
    fault = b"""<s:Envelope xmlns:s="http://schemas.xmlsoap.org/soap/envelope/"><s:Body><s:Fault>
<faultcode>SOAP-ENV:Client</faultcode><faultstring>[ISS.0088.9112] bad input</faultstring>
</s:Fault></s:Body></s:Envelope>"""
    with pytest.raises(AntalisApiError, match="bad input") as exc:
        parse_response(fault)
    assert not exc.value.retryable
    with pytest.raises(AntalisApiError, match="not XML"):
        parse_response(b"<html")


def _client(handler, **kw) -> AntalisPriceClient:
    return AntalisPriceClient(CREDS, transport=httpx.MockTransport(handler), retry_pause_seconds=0, **kw)


def test_client_sends_basic_auth_and_parses():
    seen = {}

    def handler(request: httpx.Request) -> httpx.Response:
        seen["auth"] = request.headers["authorization"]
        seen["type"] = request.headers["content-type"]
        return httpx.Response(200, content=OK)

    result = _client(handler).enquire([EnquiryLine("385709", "ZSH", Decimal(2500))])
    assert seen["auth"].startswith("Basic ") and seen["type"].startswith("text/xml")
    assert len(result.lines) == 3


def test_client_retries_server_errors_then_gives_up():
    calls = []

    def handler(request):
        calls.append(1)
        return httpx.Response(503, text="busy") if len(calls) < 2 else httpx.Response(200, content=OK)

    client = _client(handler, max_attempts=3)
    assert client.enquire([EnquiryLine("1")]).currency == "EUR"
    assert client.requests == 2

    always = _client(lambda r: httpx.Response(502, text="down"), max_attempts=2)
    with pytest.raises(AntalisApiError, match="HTTP 502"):
        always.enquire([EnquiryLine("1")])
    assert always.requests == 2


def test_client_auth_error_is_not_retried():
    client = _client(lambda r: httpx.Response(401), max_attempts=3)
    with pytest.raises(AntalisApiAuthError):
        client.enquire([EnquiryLine("1")])
    assert client.requests == 1


def test_client_backend_down_is_an_error():
    header_ok = b'<errorID xsi:type="xsd:string">0000</errorID>\n        <detailRow'
    body = OK.replace(header_ok, b"<errorID>0090</errorID><detailRow")
    client = _client(lambda r: httpx.Response(200, content=body), max_attempts=1)
    with pytest.raises(AntalisApiError, match="0090"):
        client.enquire([EnquiryLine("1")])

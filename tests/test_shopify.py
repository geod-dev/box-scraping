"""Shopify adapter: GraphQL transport (auth, retries, throttling) and the gateway's requests,
against a fake Admin API (httpx.MockTransport)."""

from __future__ import annotations

import json
import re
from collections.abc import Callable
from decimal import Decimal
from typing import Any

import httpx
import pytest

from competitor_catalog.shop.config import ShopConfig
from competitor_catalog.shop.listing import build_listing
from competitor_catalog.shop.model import (
    Collection,
    Document,
    ListingNotFound,
    ListingRef,
    ListingWrite,
    Price,
    PriceChange,
    ShopAuthError,
    ShopError,
    StockChange,
)
from competitor_catalog.shop.shopify import ShopifyGateway
from competitor_catalog.shop.shopify_client import ShopifyClient, ShopifyCredentials, store_handle
from tests.test_shop_listing import antalis_product

TOKEN = ShopifyCredentials("my-store", access_token="shpat_x")
CLIENT_APP = ShopifyCredentials("my-store", client_id="id", client_secret="secret")
REF = ListingRef("gid://shopify/Product/1", "gid://shopify/ProductVariant/11", "gid://shopify/InventoryItem/111")
STORE = {
    "shop": {"taxesIncluded": True},
    "location": {"id": "gid://shopify/Location/9"},
    "publications": {"nodes": [{"id": "gid://shopify/Publication/1"}, {"id": "gid://shopify/Publication/2"}]},
}
Handler = Callable[[str, dict[str, Any]], Any]  # (operation name, variables) -> body of the answer


class FakeAdminApi:
    """Answers GraphQL documents by operation name; records every request."""

    def __init__(self, handlers: dict[str, Handler]):
        self.handlers = {"Store": lambda op, v: {"data": STORE}, **handlers}
        self.calls: list[tuple[str, dict[str, Any], dict[str, str]]] = []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        if request.url.path == "/admin/oauth/access_token":
            self.calls.append(("token", json.loads(request.content), dict(request.headers)))
            return httpx.Response(200, json={"access_token": f"tok{len(self.calls)}", "expires_in": 86399})
        assert request.url.path == "/admin/api/2026-10/graphql.json"
        body = json.loads(request.content)
        op = re.search(r"(?:query|mutation)\s+(\w+)", body["query"]).group(1)
        self.calls.append((op, body["variables"], dict(request.headers)))
        answer = self.handlers[op](op, body["variables"])
        return answer if isinstance(answer, httpx.Response) else httpx.Response(200, json=answer)

    def ops(self) -> list[str]:
        return [op for op, _, _ in self.calls]

    def variables(self, op: str) -> dict[str, Any]:
        return next(v for name, v, _ in self.calls if name == op)


def gateway(api: FakeAdminApi, credentials: ShopifyCredentials = TOKEN, **kwargs: Any) -> ShopifyGateway:
    sleeps: list[float] = []
    client = ShopifyClient(credentials, transport=httpx.MockTransport(api), sleep=sleeps.append, **kwargs)
    shop = ShopifyGateway(client, sleep=sleeps.append)
    shop.sleeps = sleeps  # type: ignore[attr-defined]
    return shop


def ok(data: dict[str, Any]) -> Handler:
    return lambda op, v: {"data": data}


# --------------------------------------------------------------------------- transport


def test_credentials_from_the_environment():
    assert store_handle("https://My-Store.myshopify.com/admin") == "my-store"
    assert store_handle("my-store") == "my-store" and store_handle("not a store!") is None
    env = {"SHOPIFY_STORE": "my-store.myshopify.com", "SHOPIFY_ACCESS_TOKEN": "shpat_x"}
    assert ShopifyCredentials.from_env(env) == ShopifyCredentials("my-store", access_token="shpat_x")
    assert "shpat_x" not in repr(ShopifyCredentials.from_env(env))
    app = ShopifyCredentials.from_env({"SHOPIFY_STORE": "s", "SHOPIFY_CLIENT_ID": "i", "SHOPIFY_CLIENT_SECRET": "x"})
    assert app is not None and app.client_id == "i"
    assert ShopifyCredentials.from_env({"SHOPIFY_STORE": "s", "SHOPIFY_CLIENT_ID": "i"}) is None
    assert ShopifyCredentials.from_env({"SHOPIFY_ACCESS_TOKEN": "x"}) is None


def test_static_token_is_sent_and_errors_are_typed():
    api = FakeAdminApi(
        {
            "Denied": lambda op, v: {"errors": [{"message": "no scope", "extensions": {"code": "ACCESS_DENIED"}}]},
            "Broken": lambda op, v: {"errors": [{"message": "Field 'x' doesn't exist"}]},
            "Unauthorized": lambda op, v: httpx.Response(401, json={"errors": "[API] Invalid API key"}),
        }
    )
    client = gateway(api).client
    assert client.execute("query Store { shop { taxesIncluded } }") == STORE
    assert api.calls[0][2]["x-shopify-access-token"] == "shpat_x"
    with pytest.raises(ShopAuthError, match="no scope"):
        client.execute("query Denied { x }")
    with pytest.raises(ShopError, match="doesn't exist"):
        client.execute("query Broken { x }")
    with pytest.raises(ShopAuthError, match="Invalid API key"):
        client.execute("query Unauthorized { x }")


def test_client_credentials_token_is_fetched_and_renewed():
    answers = iter([httpx.Response(401, json={"errors": "expired"}), {"data": {"ok": 1}}])
    api = FakeAdminApi({"Store": lambda op, v: {"data": STORE}, "Again": lambda op, v: next(answers)})
    client = gateway(api, CLIENT_APP).client
    client.execute("query Store { x }")
    assert api.calls[0][0] == "token" and api.calls[0][1]["grant_type"] == "client_credentials"
    assert api.calls[1][2]["x-shopify-access-token"] == "tok1"
    assert client.execute("query Again { x }") == {"ok": 1}  # 401: a new token, then the same query
    assert [c[0] for c in api.calls] == ["token", "Store", "Again", "token", "Again"]


def test_throttled_and_unavailable_requests_are_retried():
    throttled = {
        "errors": [{"message": "Throttled", "extensions": {"code": "THROTTLED"}}],
        "extensions": {
            "cost": {
                "requestedQueryCost": 502,
                "throttleStatus": {"maximumAvailable": 2000, "currentlyAvailable": 2, "restoreRate": 100},
            }
        },
    }
    answers = iter([throttled, httpx.Response(503, text="busy"), {"data": {"ok": 1}}])
    api = FakeAdminApi({"Busy": lambda op, v: next(answers)})
    shop = gateway(api)
    assert shop.client.execute("query Busy { x }") == {"ok": 1}
    assert shop.sleeps == [5.0, 4.0]  # (502 - 2) / 100 s, then the backoff of the second attempt
    always_busy = FakeAdminApi({"Busy": lambda op, v: httpx.Response(502, text="bad gateway")})
    with pytest.raises(ShopError, match="HTTP 502"):
        gateway(always_busy, max_attempts=2).client.execute("query Busy { x }")


# --------------------------------------------------------------------------- gateway


def listing(**config: Any):
    return build_listing(
        antalis_product(), [], [{"price": Decimal("0.81")}], ShopConfig(**config), vat_percent=Decimal(20)
    )


def test_find_keeps_the_exact_sku():
    nodes = [
        {"id": "v1", "sku": "5036231", "product": {"id": "p1"}, "inventoryItem": {"id": "i1"}},
        {"id": "v2", "sku": "503623", "product": {"id": "p2"}, "inventoryItem": {"id": "i2"}},
    ]
    api = FakeAdminApi({"FindVariant": ok({"productVariants": {"nodes": nodes}})})
    shop = gateway(api)
    assert shop.find("503623") == ListingRef("p2", "v2", "i2")
    assert api.variables("FindVariant") == {"query": 'sku:"503623"'}
    assert shop.find('a"b') is None and api.calls[-1][1] == {"query": 'sku:"a\\"b"'}


def test_collections_are_linked_or_created_and_published():
    created = {"collectionCreate": {"collection": {"id": "c-new"}, "userErrors": []}}
    api = FakeAdminApi(
        {
            "Collection": lambda op, v: {
                "data": {"collectionByIdentifier": {"id": "c-old"} if v["handle"] == "old" else None}
            },
            "CreateCollection": ok(created),
            "Publish": ok({"publishablePublish": {"userErrors": []}}),
        }
    )
    shop = gateway(api)
    assert shop.ensure_collection(Collection("old", "Old")) == ("c-old", False)
    assert shop.ensure_collection(Collection("new", "Nouveau")) == ("c-new", True)
    assert api.variables("CreateCollection") == {"collection": {"title": "Nouveau", "handle": "new"}}
    assert api.variables("Publish")["input"] == [
        {"publicationId": "gid://shopify/Publication/1"},
        {"publicationId": "gid://shopify/Publication/2"},
    ]


def test_documents_are_hosted_and_their_urls_awaited():
    polls = iter(
        [
            [{"id": "f1", "fileStatus": "UPLOADED", "url": None}, {"id": "f0", "fileStatus": "READY", "url": "u0"}],
            [{"id": "f1", "fileStatus": "READY", "url": "u1"}],
        ]
    )
    api = FakeAdminApi(
        {
            "CreateFiles": ok({"fileCreate": {"files": [{"id": "f1"}], "userErrors": []}}),
            "FileUrls": lambda op, v: {"data": {"nodes": next(polls)}},
        }
    )
    shop = gateway(api)
    hosted = shop.host_documents([Document("https://x/pdf/new.pdf", "Fiche")], {"https://x/pdf/old.pdf": "f0"})
    assert {k: (h.file_id, h.url) for k, h in hosted.items()} == {
        "https://x/pdf/new.pdf": ("f1", "u1"),
        "https://x/pdf/old.pdf": ("f0", "u0"),
    }
    assert api.variables("CreateFiles")["files"] == [
        {"originalSource": "https://x/pdf/new.pdf", "contentType": "FILE", "filename": "new.pdf", "alt": "Fiche"}
    ]
    assert shop.sleeps == [2.0]  # one wait for the file still processed


def test_create_sends_the_whole_listing_once():
    product = {
        "id": "gid://shopify/Product/1",
        "variants": {"nodes": [{"id": REF.variant_id, "inventoryItem": {"id": REF.inventory_item_id}}]},
    }
    api = FakeAdminApi(
        {
            "CreateListing": ok({"productSet": {"product": product, "userErrors": []}}),
            "Publish": ok({"publishablePublish": {"userErrors": []}}),
        }
    )
    write = ListingWrite(listing(sku_prefix="A-"), "<p>x</p>", ("c1",), price=Price(Decimal("0.81"), Decimal("0.972")))
    assert gateway(api).save(write) == REF
    sent = api.variables("CreateListing")["input"]
    assert sent["status"] == "DRAFT" and sent["collections"] == ["c1"] and sent["descriptionHtml"] == "<p>x</p>"
    assert sent["vendor"] == "" and sent["files"][0]["contentType"] == "IMAGE"
    variant = sent["variants"][0]
    assert variant["sku"] == "A-503623" and variant["price"] == "0.97"  # incl. VAT, as the store shows prices
    assert variant["inventoryItem"] == {
        "tracked": False,
        "requiresShipping": True,
        "measurement": {"weight": {"unit": "KILOGRAMS", "value": 0.201}},
    }
    assert variant["inventoryQuantities"] == [
        {"locationId": "gid://shopify/Location/9", "name": "available", "quantity": 0}
    ]
    assert {(m["key"], m["value"]) for m in sent["metafields"]} >= {("reference", "503623"), ("min_quantity", "10")}
    assert api.ops() == ["Store", "CreateListing", "Publish"]


def test_update_keeps_what_the_shop_owns():
    api = FakeAdminApi(
        {
            "UpdateListing": ok(
                {name: {"userErrors": []} for name in ("productSet", "productVariantsBulkUpdate", "metafieldsSet")}
            )
        }
    )
    assert gateway(api).save(ListingWrite(listing(), "<p>y</p>", (), ref=REF, images=False)) == REF
    sent = api.variables("UpdateListing")
    assert sent["identifier"] == {"id": REF.product_id}
    assert "status" not in sent["input"] and "files" not in sent["input"] and "variants" not in sent["input"]
    assert sent["variants"] == [
        {
            "id": REF.variant_id,
            "inventoryItem": {"sku": "503623", "measurement": {"weight": {"unit": "KILOGRAMS", "value": 0.201}}},
        }
    ]
    assert all(m["ownerId"] == REF.product_id for m in sent["metafields"])
    assert api.ops() == ["UpdateListing"]  # no store facts needed without a price

    refused = FakeAdminApi(
        {
            "UpdateListing": ok(
                {
                    "productSet": {"userErrors": [{"field": ["input", "title"], "message": "Title is too long"}]},
                    "productVariantsBulkUpdate": {"userErrors": []},
                    "metafieldsSet": {"userErrors": []},
                }
            )
        }
    )
    with pytest.raises(ShopError, match="503623: Title is too long"):
        gateway(refused).save(ListingWrite(listing(), "", (), ref=REF))


def test_prices_are_sent_by_aliased_batches():
    refs = [ListingRef(f"p{i}", f"v{i}", f"i{i}") for i in range(30)]

    def bulk(op: str, variables: dict[str, Any]) -> dict[str, Any]:
        errors = {f"u{k[1:]}": {"userErrors": []} for k in variables if k.startswith("p")}
        if variables.get("p3") == "p3":  # aliases restart at 0 in each batch
            errors["u3"] = {"userErrors": [{"field": ["variants", "0", "price"], "message": "Price is invalid"}]}
        return {"data": errors}

    api = FakeAdminApi({"UpdateVariants": bulk})
    shop = gateway(api)
    changes = [PriceChange(r, Price(Decimal("10"), Decimal("12.004")), cost=Decimal("7.5")) for r in refs]
    failures = shop.set_prices(changes)
    assert [(f.ref.variant_id, f.message) for f in failures] == [("v3", "Price is invalid")]
    batches = [v for op, v, _ in api.calls if op == "UpdateVariants"]
    assert [len(b) // 2 for b in batches] == [25, 5]
    assert batches[0]["v0"] == [{"id": "v0", "price": "12.00", "inventoryItem": {"cost": "7.5"}}]


def test_stock_starts_tracking_then_sets_the_quantities():
    def quantities(op: str, variables: dict[str, Any]) -> dict[str, Any]:
        error = {"field": ["input", "quantities", "1", "inventoryItemId"], "message": "not stocked at the location"}
        return {"data": {"inventorySetQuantities": {"userErrors": [error]}}}

    api = FakeAdminApi({"UpdateVariants": ok({"u0": {"userErrors": []}}), "SetStock": quantities})
    other = ListingRef("p2", "v2", "i2")
    failures = gateway(api).set_stock([StockChange(REF, 40, track=True), StockChange(other, 0)])
    tracking = api.variables("UpdateVariants")
    assert tracking["v0"] == [{"id": REF.variant_id, "inventoryPolicy": "DENY", "inventoryItem": {"tracked": True}}]
    sent = api.variables("SetStock")
    assert sent["input"]["name"] == "available" and sent["input"]["reason"] == "correction"
    assert sent["input"]["quantities"][0] == {
        "inventoryItemId": REF.inventory_item_id,
        "locationId": "gid://shopify/Location/9",
        "quantity": 40,
        "changeFromQuantity": None,
    }
    assert len(sent["key"]) == 36  # idempotency key (UUID)
    assert [(f.ref, f.message) for f in failures] == [
        (REF, "batch refused: not stocked at the location"),
        (other, "not stocked at the location"),
    ]


def test_update_of_a_product_deleted_in_the_shop():
    gone = {"field": ["identifier", "id"], "message": "Product does not exist", "code": "PRODUCT_DOES_NOT_EXIST"}
    api = FakeAdminApi(
        {
            "UpdateListing": ok(
                {
                    "productSet": {"userErrors": [gone]},
                    "productVariantsBulkUpdate": {"userErrors": []},
                    "metafieldsSet": {"userErrors": []},
                }
            )
        }
    )
    with pytest.raises(ListingNotFound, match="Product does not exist"):
        gateway(api).save(ListingWrite(listing(), "", (), ref=REF))

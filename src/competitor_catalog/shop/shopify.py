"""The shop on Shopify: :class:`ShopifyGateway` implements :class:`~.model.ShopGateway` with the
Admin GraphQL API (transport in :mod:`.shopify_client`).

A listing in Shopify:

* the product: title, description, vendor, product type, status, media (images, sent again only
  when they change) and its manual collections, which the export owns (group products yourself
  with smart collections);
* one variant (option ``Title`` / ``Default Title``): SKU, price, weight, inventory item. It is
  created stocked at the primary location but not tracked (always sellable); the stock task
  starts tracking it with the first quantity it sets;
* metafields ``antalis.*``: reference, source URL, sales unit, minimum quantity, quantity step;
* new products and collections are published on every sales channel of the store (a draft
  product stays hidden anyway).

Prices are sent incl. or excl. VAT, as the store shows them (``shop.taxesIncluded``), rounded to
the cent. Access scopes of the app: ``write_products``, ``write_inventory``, ``read_locations``,
``write_publications``, ``write_files``.
"""

from __future__ import annotations

import time
import uuid
from collections.abc import Callable, Iterator, Mapping, Sequence
from dataclasses import dataclass
from decimal import ROUND_HALF_UP, Decimal
from functools import cached_property
from pathlib import PurePosixPath
from typing import Any
from urllib.parse import urlparse

from competitor_catalog.shop.model import (
    Collection,
    Document,
    Failure,
    HostedDocument,
    Listing,
    ListingNotFound,
    ListingRef,
    ListingWrite,
    Price,
    PriceChange,
    ShopAuthError,
    ShopError,
    StockChange,
)
from competitor_catalog.shop.shopify_client import ShopifyClient

METAFIELD_NAMESPACE = "antalis"
DEFAULT_OPTION = {"optionName": "Title", "name": "Default Title"}  # the single variant of a product
VARIANT_BATCH = 25  # variant updates per request (10 cost points each, 1000 per request)
STOCK_BATCH = 250  # inventory quantities per request
DOCUMENT_POLL_SECONDS = 2.0

USER_ERRORS = "userErrors { field message }"
CODED_USER_ERRORS = "userErrors { field message code }"  # the product mutations name their errors
NOT_FOUND_CODES = {"PRODUCT_DOES_NOT_EXIST", "PRODUCT_VARIANT_DOES_NOT_EXIST", "NOT_FOUND"}

STORE_QUERY = """
query Store {
  shop { taxesIncluded }
  location { id }
  publications(first: 50) { nodes { id } }
}"""

FIND_VARIANT_QUERY = """
query FindVariant($query: String!) {
  productVariants(first: 5, query: $query) { nodes { id sku product { id } inventoryItem { id } } }
}"""

COLLECTION_QUERY = """
query Collection($handle: String!) {
  collectionByIdentifier(identifier: {handle: $handle}) { id }
}"""

CREATE_COLLECTION = f"""
mutation CreateCollection($collection: CollectionCreateInput!) {{
  collectionCreate(collection: $collection) {{ collection {{ id }} {USER_ERRORS} }}
}}"""

PUBLISH = f"""
mutation Publish($id: ID!, $input: [PublicationInput!]!) {{
  publishablePublish(id: $id, input: $input) {{ {USER_ERRORS} }}
}}"""

CREATE_FILES = f"""
mutation CreateFiles($files: [FileCreateInput!]!) {{
  fileCreate(files: $files) {{ files {{ id }} {USER_ERRORS} }}
}}"""

FILE_URLS_QUERY = """
query FileUrls($ids: [ID!]!) {
  nodes(ids: $ids) { id ... on GenericFile { url fileStatus } }
}"""

CREATE_PRODUCT = f"""
mutation CreateListing($input: ProductSetInput!) {{
  productSet(synchronous: true, input: $input) {{
    product {{ id variants(first: 1) {{ nodes {{ id inventoryItem {{ id }} }} }} }}
    {USER_ERRORS}
  }}
}}"""

UPDATE_PRODUCT = f"""
mutation UpdateListing(
  $identifier: ProductSetIdentifiers!, $input: ProductSetInput!,
  $productId: ID!, $variants: [ProductVariantsBulkInput!]!, $metafields: [MetafieldsSetInput!]!
) {{
  productSet(synchronous: true, identifier: $identifier, input: $input) {{ {CODED_USER_ERRORS} }}
  productVariantsBulkUpdate(productId: $productId, variants: $variants) {{ {CODED_USER_ERRORS} }}
  metafieldsSet(metafields: $metafields) {{ {USER_ERRORS} }}
}}"""

SET_STOCK = f"""
mutation SetStock($input: InventorySetQuantitiesInput!, $key: String!) {{
  inventorySetQuantities(input: $input) @idempotent(key: $key) {{ {USER_ERRORS} }}
}}"""


@dataclass(frozen=True)
class StoreFacts:
    taxes_included: bool
    location_id: str  # primary location: the stock of the listings
    publication_ids: tuple[str, ...]  # sales channels


class ShopifyGateway:
    def __init__(
        self,
        client: ShopifyClient,
        *,
        document_wait_seconds: float = 20.0,
        sleep: Callable[[float], None] = time.sleep,
    ):
        self.client = client
        self.document_wait_seconds = document_wait_seconds
        self._sleep = sleep

    @property
    def requests(self) -> int:
        return self.client.requests

    def close(self) -> None:
        self.client.close()

    def __enter__(self) -> ShopifyGateway:
        return self

    def __exit__(self, *exc: object) -> None:
        self.close()

    @cached_property
    def store(self) -> StoreFacts:
        data = self.client.execute(STORE_QUERY)
        location = data.get("location") or {}
        if not location.get("id"):
            raise ShopError("the store has no location")
        return StoreFacts(
            taxes_included=bool((data.get("shop") or {}).get("taxesIncluded")),
            location_id=location["id"],
            publication_ids=tuple(p["id"] for p in (data.get("publications") or {}).get("nodes") or []),
        )

    # ------------------------------------------------------------------ lookups
    def find(self, sku: str) -> ListingRef | None:
        query = 'sku:"' + sku.replace("\\", "\\\\").replace('"', '\\"') + '"'
        nodes = self.client.execute(FIND_VARIANT_QUERY, {"query": query})["productVariants"]["nodes"]
        for node in nodes:  # the search is not exact: keep the variant with this very SKU
            if node.get("sku") == sku:
                return ListingRef(node["product"]["id"], node["id"], node["inventoryItem"]["id"])
        return None

    def ensure_collection(self, collection: Collection) -> tuple[str, bool]:
        found = self.client.execute(COLLECTION_QUERY, {"handle": collection.handle}).get("collectionByIdentifier")
        if found:
            return found["id"], False
        result = self.client.execute(
            CREATE_COLLECTION, {"collection": {"title": collection.title, "handle": collection.handle}}
        )["collectionCreate"]
        _raise_user_errors(result, f"collection {collection.handle}")
        collection_id = result["collection"]["id"]
        self._publish(collection_id)
        return collection_id, True

    # ------------------------------------------------------------------ documents
    def host_documents(self, new: Sequence[Document], pending: Mapping[str, str]) -> dict[str, HostedDocument]:
        file_ids = dict(pending)
        if new:
            result = self.client.execute(
                CREATE_FILES,
                {
                    "files": [
                        {"originalSource": d.url, "contentType": "FILE", "filename": _file_name(d.url), "alt": d.title}
                        for d in new
                    ]
                },
            )["fileCreate"]
            _raise_user_errors(result, "documents")
            file_ids.update({d.url: f["id"] for d, f in zip(new, result["files"], strict=True)})
        urls = self._file_urls(list(file_ids.values()))
        return {source: HostedDocument(file_id, urls.get(file_id)) for source, file_id in file_ids.items()}

    def _file_urls(self, ids: list[str]) -> dict[str, str]:
        """URL of each file the store has processed, waiting a little for the new ones."""
        if not ids:
            return {}
        urls: dict[str, str] = {}
        polls = 1 + int(self.document_wait_seconds // DOCUMENT_POLL_SECONDS)
        for poll in range(polls):
            if poll:
                self._sleep(DOCUMENT_POLL_SECONDS)
            nodes = self.client.execute(FILE_URLS_QUERY, {"ids": ids})["nodes"]
            urls.update({n["id"]: n["url"] for n in nodes if n and n.get("fileStatus") == "READY" and n.get("url")})
            ids = [i for i in ids if i not in urls]
            if not ids:
                break
        return urls

    # ------------------------------------------------------------------ listings
    def save(self, write: ListingWrite) -> ListingRef:
        return self._update(write, write.ref) if write.ref else self._create(write)

    def _create(self, write: ListingWrite) -> ListingRef:
        listing = write.listing
        variant = {
            "optionValues": [DEFAULT_OPTION],
            "sku": listing.sku,
            "price": self._money(write.price) if write.price else "0.00",
            "inventoryPolicy": "DENY",
            "inventoryItem": {"tracked": False, "requiresShipping": True, **_measurement(listing)},
            "inventoryQuantities": [{"locationId": self.store.location_id, "name": "available", "quantity": 0}],
        }
        product_input = {
            **self._product_fields(write),
            "status": (write.status or "draft").upper(),
            "productOptions": [{"name": DEFAULT_OPTION["optionName"], "values": [{"name": DEFAULT_OPTION["name"]}]}],
            "variants": [variant],
            "metafields": _metafields(listing),
        }
        result = self.client.execute(CREATE_PRODUCT, {"input": product_input})["productSet"]
        _raise_user_errors(result, listing.sku)
        product = result["product"]
        node = product["variants"]["nodes"][0]
        self._publish(product["id"])
        return ListingRef(product["id"], node["id"], node["inventoryItem"]["id"])

    def _update(self, write: ListingWrite, ref: ListingRef) -> ListingRef:
        product_input = self._product_fields(write)
        if write.status:
            product_input["status"] = write.status.upper()
        variant: dict[str, Any] = {
            "id": ref.variant_id,
            "inventoryItem": {"sku": write.listing.sku, **_measurement(write.listing)},
        }
        if write.price:
            variant["price"] = self._money(write.price)
        data = self.client.execute(
            UPDATE_PRODUCT,
            {
                "identifier": {"id": ref.product_id},
                "input": product_input,
                "productId": ref.product_id,
                "variants": [variant],
                "metafields": [{**m, "ownerId": ref.product_id} for m in _metafields(write.listing)],
            },
        )
        for name in ("productSet", "productVariantsBulkUpdate", "metafieldsSet"):
            errors = data[name].get("userErrors") or []
            if any(e.get("code") in NOT_FOUND_CODES for e in errors):
                raise ListingNotFound(f"{write.listing.sku}: {_messages(errors)}")
            _raise_user_errors(data[name], write.listing.sku)
        return ref

    def _product_fields(self, write: ListingWrite) -> dict[str, Any]:
        listing = write.listing
        fields: dict[str, Any] = {
            "title": listing.title,
            "descriptionHtml": write.description_html,
            "vendor": listing.vendor or "",
            "productType": listing.product_type or "",
            "collections": list(write.collection_ids),
        }
        if write.images:
            fields["files"] = [{"originalSource": i.url, "alt": i.alt, "contentType": "IMAGE"} for i in listing.images]
        return fields

    def _publish(self, publishable_id: str) -> None:
        if not self.store.publication_ids:
            return
        result = self.client.execute(
            PUBLISH,
            {"id": publishable_id, "input": [{"publicationId": p} for p in self.store.publication_ids]},
        )["publishablePublish"]
        _raise_user_errors(result, f"publication of {publishable_id}")

    # ------------------------------------------------------------------ prices and stock
    def set_prices(self, changes: Sequence[PriceChange]) -> list[Failure]:
        updates = []
        for change in changes:
            fields: dict[str, Any] = {"price": self._money(change.price)}
            if change.cost is not None:
                fields["inventoryItem"] = {"cost": str(change.cost)}
            updates.append((change.ref, fields))
        return self._update_variants(updates)

    def set_stock(self, changes: Sequence[StockChange]) -> list[Failure]:
        failures = self._update_variants(
            [(c.ref, {"inventoryPolicy": "DENY", "inventoryItem": {"tracked": True}}) for c in changes if c.track]
        )
        refused = {f.ref for f in failures}
        for batch in _chunks([c for c in changes if c.ref not in refused], STOCK_BATCH):
            failures.extend(self._set_quantities(batch))
        return failures

    def _set_quantities(self, batch: list[StockChange]) -> list[Failure]:
        variables = {
            "key": str(uuid.uuid4()),  # the same key on every retry of this batch: applied once
            "input": {
                "name": "available",
                "reason": "correction",
                "quantities": [
                    {
                        "inventoryItemId": c.ref.inventory_item_id,
                        "locationId": self.store.location_id,
                        "quantity": c.quantity,
                        "changeFromQuantity": None,  # the supplier's quantity wins over the current one
                    }
                    for c in batch
                ],
            },
        }
        try:
            errors = self.client.execute(SET_STOCK, variables)["inventorySetQuantities"]["userErrors"]
        except ShopAuthError:
            raise
        except ShopError as exc:
            return [Failure(c.ref, str(exc)) for c in batch]
        if not errors:
            return []
        by_index = _errors_by_index(errors, "quantities")
        general = _messages(errors)
        return [Failure(c.ref, by_index.get(i) or f"batch refused: {general}") for i, c in enumerate(batch)]

    def _update_variants(self, updates: list[tuple[ListingRef, dict[str, Any]]]) -> list[Failure]:
        """``productVariantsBulkUpdate`` of several products in one request (aliases)."""
        failures: list[Failure] = []
        for batch in _chunks(updates, VARIANT_BATCH):
            params, calls, variables = [], [], {}
            for i, (ref, fields) in enumerate(batch):
                params.append(f"$p{i}: ID!, $v{i}: [ProductVariantsBulkInput!]!")
                calls.append(f"u{i}: productVariantsBulkUpdate(productId: $p{i}, variants: $v{i}) {{ {USER_ERRORS} }}")
                variables[f"p{i}"] = ref.product_id
                variables[f"v{i}"] = [{"id": ref.variant_id, **fields}]
            query = f"mutation UpdateVariants({', '.join(params)}) {{\n  " + "\n  ".join(calls) + "\n}"
            try:
                data = self.client.execute(query, variables)
            except ShopAuthError:
                raise
            except ShopError as exc:
                failures.extend(Failure(ref, str(exc)) for ref, _ in batch)
                continue
            for i, (ref, _) in enumerate(batch):
                errors = (data.get(f"u{i}") or {}).get("userErrors") or []
                if errors:
                    failures.append(Failure(ref, _messages(errors)))
        return failures

    def _money(self, price: Price) -> str:
        amount = price.gross if self.store.taxes_included else price.net
        return str(amount.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP))


def _metafields(listing: Listing) -> list[dict[str, str]]:
    values = [
        ("reference", "single_line_text_field", listing.reference),
        ("source_url", "url", listing.source_url),
        ("sales_unit", "single_line_text_field", listing.sales_unit or ""),
        ("min_quantity", "number_integer", str(listing.min_quantity)),
        ("quantity_step", "number_integer", str(listing.quantity_step)),
    ]
    return [
        {"namespace": METAFIELD_NAMESPACE, "key": key, "type": type_, "value": value}
        for key, type_, value in values
        if value
    ]


def _measurement(listing: Listing) -> dict[str, Any]:
    if listing.weight_kg is None:
        return {}
    return {"measurement": {"weight": {"unit": "KILOGRAMS", "value": listing.weight_kg}}}


def _file_name(url: str) -> str:
    return PurePosixPath(urlparse(url).path).name or "document.pdf"


def _raise_user_errors(result: Mapping[str, Any], subject: str) -> None:
    errors = result.get("userErrors") or []
    if errors:
        raise ShopError(f"{subject}: {_messages(errors)}")


def _messages(errors: list[dict[str, Any]]) -> str:
    return "; ".join(e["message"] for e in errors)


def _errors_by_index(errors: list[dict[str, Any]], list_field: str) -> dict[int, str]:
    """``field: ["input", "quantities", "3", "quantity"]`` -> {3: message}."""
    result: dict[int, str] = {}
    for error in errors:
        path = [str(p) for p in error.get("field") or []]
        if list_field in path and path.index(list_field) + 1 < len(path):
            index = path[path.index(list_field) + 1]
            if index.isdigit():
                result[int(index)] = error["message"]
    return result


def _chunks[T](items: Sequence[T], size: int) -> Iterator[list[T]]:
    for start in range(0, len(items), size):
        yield list(items[start : start + size])

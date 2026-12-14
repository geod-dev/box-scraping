"""In-memory shop behind the :class:`~competitor_catalog.shop.model.ShopGateway` port."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from itertools import count

from competitor_catalog.shop.model import (
    Collection,
    Document,
    Failure,
    HostedDocument,
    ListingNotFound,
    ListingRef,
    ListingWrite,
    Price,
    PriceChange,
    ShopError,
    StockChange,
)


@dataclass
class FakeListing:
    ref: ListingRef
    sku: str
    title: str = ""
    description_html: str = ""
    collection_ids: tuple[str, ...] = ()
    images: tuple[str, ...] = ()
    status: str = "draft"
    price: Price | None = None
    cost: object = None
    tracked: bool = False
    quantity: int = 0
    writes: list[ListingWrite] = field(default_factory=list)


class FakeShop:
    def __init__(
        self,
        *,
        failing_skus: tuple[str, ...] = (),
        refused: tuple[str, ...] = (),
        documents_down: bool = False,
        processing: tuple[str, ...] = (),
    ):
        self.failing_skus = failing_skus  # saving these listings fails
        self.refused = refused  # prices and stock refused for these SKUs
        self.documents_down = documents_down
        self.processing = set(processing)  # document URLs the shop has not processed yet
        self.listings: dict[str, FakeListing] = {}  # by SKU
        self.collections: dict[str, str] = {}  # handle -> id
        self.files: dict[str, str] = {}  # file id -> source URL
        self.price_calls = 0
        self.stock_calls = 0
        self.requests = 0
        self._ids = count(1)

    def listing(self, sku: str) -> FakeListing:
        return self.listings[sku]

    # -- the port
    def find(self, sku: str) -> ListingRef | None:
        self.requests += 1
        found = self.listings.get(sku)
        return found.ref if found else None

    def ensure_collection(self, collection: Collection) -> tuple[str, bool]:
        self.requests += 1
        if collection.handle in self.collections:
            return self.collections[collection.handle], False
        self.collections[collection.handle] = f"gid://shopify/Collection/{next(self._ids)}"
        return self.collections[collection.handle], True

    def host_documents(self, new: Sequence[Document], pending: Mapping[str, str]) -> dict[str, HostedDocument]:
        self.requests += 1
        if self.documents_down:
            raise ShopError("fileCreate: service unavailable")
        for document in new:
            self.files[f"gid://shopify/GenericFile/{next(self._ids)}"] = document.url
        wanted = {d.url for d in new} | set(pending)
        return {
            source: HostedDocument(
                file_id, None if source in self.processing else f"https://cdn.shop/{file_id.rsplit('/', 1)[1]}.pdf"
            )
            for file_id, source in self.files.items()
            if source in wanted
        }

    def save(self, write: ListingWrite) -> ListingRef:
        self.requests += 1
        sku = write.listing.sku
        if sku in self.failing_skus:
            raise ShopError(f"{sku}: product refused")
        if write.ref is not None and (sku not in self.listings or self.listings[sku].ref != write.ref):
            raise ListingNotFound(f"{sku}: Product does not exist")
        if write.ref is None:
            n = next(self._ids)
            ref = ListingRef(f"gid://shopify/Product/{n}", f"gid://shopify/ProductVariant/{n}", f"gid://inv/{n}")
            self.listings[sku] = FakeListing(ref, sku, price=write.price or Price(0, 0))
        listing = self.listings[sku]
        listing.writes.append(write)
        listing.title = write.listing.title
        listing.description_html = write.description_html
        listing.collection_ids = write.collection_ids
        if write.images:
            listing.images = tuple(i.url for i in write.listing.images)
        if write.status:
            listing.status = write.status
        if write.price:
            listing.price = write.price
        return listing.ref

    def set_prices(self, changes: Sequence[PriceChange]) -> list[Failure]:
        self.price_calls += 1
        failures = []
        for change in changes:
            listing = self._by_ref(change.ref)
            if listing.sku in self.refused:
                failures.append(Failure(change.ref, "price refused"))
            else:
                listing.price, listing.cost = change.price, change.cost
        return failures

    def set_stock(self, changes: Sequence[StockChange]) -> list[Failure]:
        self.stock_calls += 1
        failures = []
        for change in changes:
            listing = self._by_ref(change.ref)
            if listing.sku in self.refused:
                failures.append(Failure(change.ref, "quantity refused"))
                continue
            listing.tracked = listing.tracked or change.track
            listing.quantity = change.quantity
        return failures

    def close(self) -> None:
        pass

    def __enter__(self) -> FakeShop:
        return self

    def __exit__(self, *exc: object) -> None:
        pass

    def _by_ref(self, ref: ListingRef) -> FakeListing:
        return next(listing for listing in self.listings.values() if listing.ref == ref)

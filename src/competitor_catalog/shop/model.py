"""What the scraper writes to the shop, and the port it goes through (:class:`ShopGateway`).

Nothing here knows the shop platform: the Shopify adapter (:mod:`.shopify`) implements the port,
the worker tasks only use it, and the tests use an in-memory fake.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from decimal import Decimal
from typing import Literal, Protocol

Status = Literal["active", "draft"]  # active = published in the sales channels, draft = hidden


class ShopError(Exception):
    """The shop refused a request or did not answer: the product or batch concerned fails."""


class ShopAuthError(ShopError):
    """The shop refused the credentials or a permission: every request would fail, the task stops."""


class ListingNotFound(ShopError):
    """The listing is no longer in the shop (deleted there)."""


@dataclass(frozen=True)
class Collection:
    """A group of products of the shop, made from a category of the reference catalog."""

    handle: str  # stable key (and URL) of the collection
    title: str


@dataclass(frozen=True)
class Image:
    url: str  # public URL, downloaded by the shop
    alt: str


@dataclass(frozen=True)
class Document:
    """A technical sheet (PDF), hosted by the shop and linked from the description."""

    url: str  # public URL of the source file
    title: str


@dataclass(frozen=True)
class HostedDocument:
    file_id: str
    url: str | None  # None while the shop is still processing the file


@dataclass(frozen=True)
class Price:
    net: Decimal  # excl. VAT
    gross: Decimal  # incl. VAT


@dataclass(frozen=True)
class Listing:
    """One reference product as the shop shows it (built by :func:`.listing.build_listing`)."""

    reference: str  # catalog reference (Antalis product number)
    sku: str
    title: str
    summary: str  # short description
    paragraphs: tuple[str, ...]  # long description
    characteristics: tuple[tuple[str, str], ...]  # (label, value), in page order
    vendor: str | None
    product_type: str | None  # the leaf category
    collections: tuple[Collection, ...]  # the category path, top first
    images: tuple[Image, ...]
    documents: tuple[Document, ...]
    weight_kg: float | None
    sales_unit: str | None  # e.g. "carton": one shop unit is one sales unit of the catalog
    min_quantity: int
    quantity_step: int
    source_url: str
    placeholder_price: Price | None  # scraped catalog price of one sales unit


@dataclass(frozen=True)
class ListingRef:
    """Where a listing lives in the shop."""

    product_id: str
    variant_id: str
    inventory_item_id: str


@dataclass(frozen=True)
class ListingWrite:
    """One creation (``ref`` None) or update of a listing."""

    listing: Listing
    description_html: str
    collection_ids: tuple[str, ...]
    ref: ListingRef | None = None
    images: bool = True  # send the images; False keeps the ones in the shop
    status: Status | None = None  # None keeps the status (a creation is a draft)
    price: Price | None = None  # None keeps the price (a creation is at 0)


@dataclass(frozen=True)
class PriceChange:
    ref: ListingRef
    price: Price
    cost: Decimal | None = None  # purchase cost of one unit, excl. VAT (margin reports of the shop)


@dataclass(frozen=True)
class StockChange:
    ref: ListingRef
    quantity: int
    track: bool = False  # the listing is not tracked yet: start tracking its inventory


@dataclass(frozen=True)
class Failure:
    ref: ListingRef
    message: str


class ShopGateway(Protocol):
    """The operations the worker tasks need from the shop."""

    @property
    def requests(self) -> int:
        """Requests sent so far (job counters)."""
        ...

    def find(self, sku: str) -> ListingRef | None:
        """The listing that sells this SKU, if the shop has one."""
        ...

    def ensure_collection(self, collection: Collection) -> tuple[str, bool]:
        """(collection id, created): an existing collection with this handle is only linked."""
        ...

    def host_documents(self, new: Sequence[Document], pending: Mapping[str, str]) -> dict[str, HostedDocument]:
        """Hosts the ``new`` documents and reads the URL of the ``pending`` ones (source URL ->
        file id, hosted earlier); returns source URL -> hosted document."""
        ...

    def save(self, write: ListingWrite) -> ListingRef:
        """Creates or updates one listing; :class:`ListingNotFound` when the listing to update was
        deleted in the shop."""
        ...

    def set_prices(self, changes: Sequence[PriceChange]) -> list[Failure]:
        """Applies the changes; returns the ones the shop refused."""
        ...

    def set_stock(self, changes: Sequence[StockChange]) -> list[Failure]:
        """Sets the available quantities; returns the ones the shop refused."""
        ...

    def close(self) -> None: ...

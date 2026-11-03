"""carton.fr adapter: server-rendered ASP.NET pages, and the plan page is the whole catalog.

* ``/plan-du-site`` (the only root): 8 top families (``h2 > a[href$="/f"]``), 32 sub-families (``strong > a``) and the
  74 family pages (``li > a[href$="/pr"]``). Nothing else on the site is crawled.
* ``/{slug}/f`` family page: its category row (breadcrumb = ancestors), its product cards, and the number of products
  announced in the lead ("25 références en stock"). A top family lists the products of its whole subtree.
* ``/{slug}/pr`` product page: a family with one to four variants. One ``ProductData`` per variant row (see
  :mod:`.product_page`), all sharing the family URL; the price tiers of each variant are read by :mod:`.prices`.
"""

from __future__ import annotations

import re
from urllib.parse import quote, unquote, urljoin, urlsplit, urlunsplit

from lxml.html import HtmlElement

from competitor_catalog.adapters.carton.prices import price_snapshot
from competitor_catalog.adapters.carton.product_page import (
    BASE,
    ProductPage,
    Row,
    attributes_of,
    is_product_page,
    read_product_page,
    title_of,
)
from competitor_catalog.core.adapter import CompetitorAdapter
from competitor_catalog.core.errors import PageParseError, UnexpectedPageError
from competitor_catalog.core.html import attr, first, parse_html, text_of
from competitor_catalog.core.normalize import fold
from competitor_catalog.core.types import (
    CategoryData,
    CategoryRef,
    ListingPage,
    PageKind,
    ProductData,
    ProductLink,
    ProductPricePage,
)
from competitor_catalog.http.base import FetchedPage

PLAN_TITLE = "plan du site"
PLAN_TOP_LINKS = "main h2 > a[href$='/f']"
PLAN_CATEGORY_LINKS = "main h2 > a[href$='/f'], main strong > a[href$='/f']"  # union: document order
PLAN_PRODUCT_LINKS = "main li > a[href$='/pr']"
FAMILY_MARKERS = ("h1.page-header__title", ".page-header__lead", "nav.site-breadcrumb")
FAMILY_CARD_LINKS = "main article.product-card h3.product-card__title a[href$='/pr']"
BREADCRUMB_LINKS = "nav.site-breadcrumb a.site-breadcrumb__item"
LEAD_COUNT = re.compile(r"^(\d+)\s+r[ée]f[ée]rences?")
FAMILY_KINDS = {1: "top_family", 2: "sub_family"}  # by breadcrumb depth


def norm_url(url: str, base: str = BASE) -> str:
    """Canonical carton.fr URL: https, lower-case host and path, percent-encoded UTF-8 path, no trailing slash, no
    query, no fragment. The path is decoded before the case change, so the spellings of an accented slug
    (``papier-alvéole``, ``papier-alv%C3%A9ole``, upper case) are one URL."""
    parts = urlsplit(urljoin(base, url.strip()))
    path = unquote(parts.path).lower()
    if len(path) > 1:
        path = path.rstrip("/")
    return urlunsplit(("https", parts.netloc.lower(), quote(path, safe="/-._~"), "", ""))


def _document(page: FetchedPage) -> HtmlElement:
    if "</html>" not in page.text:
        raise UnexpectedPageError("truncated page", url=page.requested_url)
    if page.text.lstrip()[:1] != "<":
        raise UnexpectedPageError("not an HTML page (error body)", url=page.requested_url)
    return parse_html(page.text)


def _is_plan(doc: HtmlElement) -> bool:
    title = fold(text_of(first(doc, "h1")) or "")
    return title == PLAN_TITLE and bool(doc.cssselect(PLAN_TOP_LINKS))


def _is_family(doc: HtmlElement) -> bool:
    return all(first(doc, selector) is not None for selector in FAMILY_MARKERS)


def _announced_count(lead: str, url: str) -> int:
    """Products announced by a family lead; an unreadable lead is an error, never an empty family."""
    if fold(lead).startswith("aucun produit"):
        return 0
    match = LEAD_COUNT.match(lead)
    if match is None:
        raise UnexpectedPageError("family page: announced product count not readable", url=url)
    return int(match.group(1))


class CartonAdapter(CompetitorAdapter):
    def normalize_url(self, url: str, base: str | None = None) -> str:
        return norm_url(url, base or self.config.base_url)

    def is_in_scope(self, category_url: str, ancestors_urls: list[str], root_urls: set[str]) -> bool:
        # The plan is the only root and lists the whole tree: every family it lists is in scope.
        return True

    # ------------------------------------------------------------------ contract
    def classify(self, page: FetchedPage) -> PageKind:
        doc = _document(page)
        if is_product_page(doc):
            return PageKind.PRODUCT
        if _is_plan(doc) or _is_family(doc):
            return PageKind.LISTING
        raise UnexpectedPageError("not a carton.fr catalog page", url=page.requested_url)

    def parse_listing(self, page: FetchedPage) -> ListingPage:
        doc = _document(page)
        if _is_plan(doc):
            return self._plan(page, doc)
        if _is_family(doc):
            return self._family(page, doc)
        raise UnexpectedPageError("not a carton.fr listing page", url=page.requested_url)

    def parse_product(self, page: FetchedPage) -> ProductData:
        products = self.parse_products(page)
        if len(products) != 1:
            raise PageParseError("multi-variant page: use parse_products", url=page.requested_url)
        return products[0]

    def parse_prices(self, page: FetchedPage) -> ProductPricePage:
        prices = self.parse_price_pages(page)
        if len(prices) != 1:
            raise PageParseError("multi-variant page: use parse_price_pages", url=page.requested_url)
        return prices[0]

    def parse_products(self, page: FetchedPage) -> list[ProductData]:
        family, url = self._family_page(page)
        crumbs = self._breadcrumb(family, page)
        variants: list[ProductData] = []
        skipped: list[str] = []
        first_error: PageParseError | None = None
        for row in family.rows:
            # one unusable row (no usable price tier...) must not take its siblings down
            try:
                variants.append(self._variant(family, url, crumbs, row))
            except PageParseError as exc:
                first_error = first_error or exc
                skipped.append(str(exc))
        if not variants:
            raise first_error or PageParseError("page shows no variant row", url=page.requested_url)
        for message in skipped:
            for variant in variants:
                variant.warnings.append(f"variant skipped, unusable row ({message})")
        return variants

    def parse_price_pages(self, page: FetchedPage) -> list[ProductPricePage]:
        family, url = self._family_page(page)
        pages: list[ProductPricePage] = []
        first_error: PageParseError | None = None
        for row in family.rows:
            try:  # an unusable row is left out: its siblings are still refreshed
                prices = price_snapshot(row, self.config.default_currency)
            except PageParseError as exc:
                first_error = first_error or exc
                continue
            pages.append(ProductPricePage(url=url, catalog_reference=row.ref, prices=prices))
        if not pages:
            raise first_error or PageParseError("page shows no variant row", url=page.requested_url)
        return pages

    # ------------------------------------------------------------------ listings
    def _plan(self, page: FetchedPage, doc: HtmlElement) -> ListingPage:
        url = self.normalize_url(page.final_url or page.requested_url)
        warnings: list[str] = []
        tops: list[str] = []
        subs: list[str] = []
        for link in doc.cssselect(PLAN_CATEGORY_LINKS):
            href = self.normalize_url(attr(link, "href") or "")
            if link.getparent().tag == "h2":
                tops.append(href)
            else:
                if not tops:
                    warnings.append(f"sub-family listed before any top family: {href}")
                subs.append(href)
        products = [self.normalize_url(attr(a, "href") or "") for a in doc.cssselect(PLAN_PRODUCT_LINKS)]
        if not tops or not products:
            raise PageParseError("plan page without top families or product links", url=page.requested_url)
        return ListingPage(
            url=url,
            category=None,
            child_category_urls=list(dict.fromkeys([*tops, *subs])),
            product_links=[ProductLink(url=u) for u in dict.fromkeys(products)],
            warnings=warnings,
        )

    def _family(self, page: FetchedPage, doc: HtmlElement) -> ListingPage:
        url = self.normalize_url(page.final_url or page.requested_url)
        ancestors: list[CategoryRef] = []
        for item in doc.cssselect(BREADCRUMB_LINKS):
            href = attr(item, "href")
            if not href:
                raise PageParseError("family breadcrumb item without link", url=page.requested_url)
            ancestors.append(CategoryRef(url=self.normalize_url(href), name=text_of(item) or None))
        kind = FAMILY_KINDS.get(len(ancestors))
        if kind is None:
            raise PageParseError(f"family page with {len(ancestors)} breadcrumb levels", url=page.requested_url)
        lead = text_of(first(doc, ".page-header__lead")) or ""
        expected = _announced_count(lead, page.requested_url)
        links = list(dict.fromkeys(self.normalize_url(attr(a, "href") or "") for a in doc.cssselect(FAMILY_CARD_LINKS)))
        warnings: list[str] = []
        if len(links) != expected:
            warnings.append(f"lead announces {expected} product(s), {len(links)} listed")
        category = CategoryData(
            url=url,
            name=text_of(first(doc, "h1.page-header__title")) or "",
            kind=kind,
            ancestors=ancestors,
            extra={"lead": lead},
        )
        return ListingPage(
            url=url,
            category=category,
            product_links=[ProductLink(url=u) for u in links],
            expected_item_count=expected,
            warnings=warnings,
        )

    # ------------------------------------------------------------------ products
    def _family_page(self, page: FetchedPage) -> tuple[ProductPage, str]:
        family = read_product_page(_document(page), page.requested_url)
        url = self.normalize_url(f"/{family.slug}/pr" if family.slug else page.requested_url)
        return family, url

    def _breadcrumb(self, family: ProductPage, page: FetchedPage) -> list[CategoryRef]:
        refs: list[CategoryRef] = []
        for href, name in family.crumbs:
            if not href:
                raise PageParseError("product breadcrumb item without link", url=page.requested_url)
            refs.append(CategoryRef(url=self.normalize_url(href), name=name or None))
        if len(refs) < 2:
            raise PageParseError("product page without category breadcrumb", url=page.requested_url)
        return refs

    def _variant(self, family: ProductPage, url: str, crumbs: list[CategoryRef], row: Row) -> ProductData:
        prices = price_snapshot(row, self.config.default_currency)
        attributes, normalized = attributes_of(row, self.config.options.get("attribute_mapping") or {})
        meta = prices.metadata
        return ProductData(
            url=url,
            catalog_reference=row.ref,
            prices=prices,
            external_id=row.idm,
            title=title_of(family.name, row) or None,
            description=row.info or None,
            long_description=None,
            brand=None,  # the site's JSON-LD says "carton.fr" for every product: kept in extra
            attributes=attributes,
            normalized_attributes=normalized,
            images=list(family.images),
            category=crumbs[-1],  # the sub-family
            breadcrumb=crumbs,
            extra={
                "family_url": url,
                "family_name": family.name,
                "family_sku": family.sku or None,
                "family_product_id": family.product_id,
                "table_index": row.table_index,
                "row_id": row.row_id,
                "price_header": row.price_header,
                "sold_by_label": row.sold_label,
                "pieces_per_site_unit": meta["pieces_per_site_unit"],
                "min_order_quantity": meta["min_order_quantity"],
                "order_step": meta["order_step"],
                "pallet_quantity_unit": "pack" if meta["site_price_unit"] == "pack" else "piece",
                "site_brand": "carton.fr",
                "available": not row.unavailable,
                "availability": meta["availability"],
            },
            warnings=[*family.warnings, *prices.warnings],
        )

"""carton.fr product pages (``/{slug}/pr``): the variants table, read into one :class:`Row` per variant.

A family page holds one or two ``table.product-formats``. Structure, checked on the 74 product samples (290 rows):

* the k-th ``th`` of the header row names the k-th ``td`` of each row. Column sets vary between families, the
  second table of a page has ``prdcol-N`` classes with offsets: positions come from the headers only;
* the property cells end at the first ``td.product-formats-row__cell--unit-price`` (4 price cells follow);
* ``data-tarifs`` is the site's price breakpoints ``[{"mi", "ma", "mo"}]`` (``ma`` inclusive, last ``ma`` 999999,
  ``mo`` the HT price per quantity unit), ``data-nbparconditionnement`` the order step, ``data-nbparpalette`` the
  pallet quantity, ``data-idm`` the variant uuid, ``id="r-N"`` the row;
* a row of class ``unavailable`` is out of stock (the JSON-LD availability is always InStock);
* the JSON-LD ``Product.sku`` is the family code: rows of another family (cross-sell) can appear and are dropped.

Pure functions: no I/O, no adapter state. Prices are read by :mod:`.prices`.
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass
from decimal import Decimal
from typing import Any
from urllib.parse import urljoin

from lxml.html import HtmlElement

from competitor_catalog.core.errors import PageParseError, UnexpectedPageError
from competitor_catalog.core.html import attr, first, json_ld_of_type, text_of
from competitor_catalog.core.normalize import (
    build_attribute,
    build_normalized_attributes,
    clean_text,
    fold,
    parse_decimal,
)

BASE = "https://www.carton.fr"
# Tier headers of the table: "1", "2 à 4", "10 et +", "- de 100", "1 boite", "2 à 4 boites"
TIER_LABEL = re.compile(r"^(-\s*de\s+\d+|\d+(\s*(et\s*\+|à\s*\d+|boites?.*))?)$", re.IGNORECASE)
FOOTNOTE = re.compile(r"^[A-Z]{2,4}\s*\(\d+\)$")  # "BAL (1)": a footnote marker, not a title part
SOLD_BY = "Paquet de"  # data-label of the sold-by cell, whatever its header ("Vendu par", "Vendu par pack de"...)
PALLET = "Palette de"  # data-label of the pallet cell ("0" = no pallet quantity)


@dataclass(frozen=True)
class Cell:
    header: str  # name of the column (th of the header row)
    text: str
    label: str | None  # data-label of the td


@dataclass
class Row:
    """One variant: a ``tbody`` row of a variants table."""

    ref: str
    idm: str | None
    row_id: str | None
    unavailable: bool
    table_index: int
    group: str | None  # dimension group title of the table ("Dimensions intérieures"), None when absent
    price_header: str  # "Prix unitaire (€ HT)", "Prix du pack (€ HT)"...
    cells: list[Cell]  # property cells, reference excluded
    sold: int | None  # sold-by cell value (pieces per order step, or per pack)
    sold_label: str | None  # header of the sold-by column
    nbc: int | None  # data-nbparconditionnement
    nbp: int | None  # data-nbparpalette
    tarifs: list[tuple[int, int, Decimal]] | None  # (mi, ma, mo) from data-tarifs; None when the attribute is absent
    visible: list[Decimal | None]  # the displayed unit prices, used when data-tarifs is absent
    tier_labels: list[str]  # the displayed tier headers, same
    info: str | None  # text of the "Info" column


@dataclass
class ProductPage:
    name: str  # family name (h1)
    sku: str  # JSON-LD sku: the family code ("" when absent)
    slug: str | None  # hidden input: the family's own URL slug
    product_id: str | None  # hidden input idProduit
    crumbs: list[tuple[str | None, str]]  # breadcrumb (href, name): Accueil, top family, sub family
    rows: list[Row]  # kept variants, page order, unique
    images: list[dict[str, Any]]
    warnings: list[str]


def is_product_page(doc: HtmlElement) -> bool:
    return (
        bool(doc.cssselect("table.product-formats"))
        and json_ld_of_type(doc, "Product") is not None
        and first(doc, "h1") is not None
    )


def read_product_page(doc: HtmlElement, url: str) -> ProductPage:
    if not is_product_page(doc):
        raise UnexpectedPageError("not a carton.fr product page", url=url)
    sku = str((json_ld_of_type(doc, "Product") or {}).get("sku") or "")
    warnings: list[str] = []
    rows: list[Row] = []
    for index, table in enumerate(doc.cssselect("table.product-formats")):
        rows.extend(_table_rows(table, index, url))

    prefix = fold(sku)
    belongs = [not prefix or fold(row.ref).startswith(prefix) for row in rows]
    if not any(belongs):
        warnings.append("no variant reference starts with the family sku: every row kept")
        kept = rows
    else:
        if not all(belongs):
            dropped = [row.ref for row, ok in zip(rows, belongs, strict=True) if not ok]
            warnings.append("cross-sell rows ignored: " + ", ".join(dropped))
        kept = [row for row, ok in zip(rows, belongs, strict=True) if ok]

    unique: list[Row] = []
    seen: set[str] = set()
    for row in kept:
        key = row.idm or row.ref
        if key in seen:
            warnings.append(f"duplicate row {row.ref} ignored")
            continue
        seen.add(key)
        unique.append(row)

    return ProductPage(
        name=text_of(first(doc, "h1")) or "",
        sku=sku,
        slug=attr(first(doc, 'input[name="slug"]'), "value"),
        product_id=attr(first(doc, 'input[name="idProduit"]'), "value"),
        crumbs=[
            (attr(a, "href"), text_of(a) or "") for a in doc.cssselect("nav.site-breadcrumb a.site-breadcrumb__item")
        ],
        rows=unique,
        images=_images(doc),
        warnings=warnings,
    )


def _images(doc: HtmlElement) -> list[dict[str, Any]]:
    images: list[dict[str, Any]] = []
    for img in doc.cssselect("img.product-thumbnail"):
        src = attr(img, "src")
        if not src:
            continue
        thumbnail = urljoin(BASE, src)
        if any(item["thumbnail_url"] == thumbnail for item in images):
            continue
        images.append(
            {
                "url": urljoin(BASE, src.replace("/sm_", "/xl_")),
                "name": attr(img, "data-image"),
                "thumbnail_url": thumbnail,
            }
        )
    return images


def _table_rows(table: HtmlElement, index: int, url: str) -> list[Row]:
    heads = [text_of(th) or "" for th in table.cssselect("thead tr.product-formats-header th")]
    preheader = [text_of(th) or "" for th in table.cssselect("thead tr.product-formats-preheader th")]
    group = next((title for title in preheader if title and not title.startswith("Prix")), None)
    price_header = next((title for title in preheader if title.startswith("Prix")), "")
    first_price = next((i for i, head in enumerate(heads) if TIER_LABEL.match(head)), len(heads))
    tier_labels = heads[first_price : first_price + 4]
    body = table.cssselect("tbody tr.product-formats-row")
    if not body:
        raise PageParseError("variants table without rows", url=url)
    return [_row(tr, heads, index, group, price_header, tier_labels, url) for tr in body]


def _row(
    tr: HtmlElement,
    heads: list[str],
    table_index: int,
    group: str | None,
    price_header: str,
    tier_labels: list[str],
    url: str,
) -> Row:
    cells: list[Cell] = []
    for i, td in enumerate(tr.xpath("./td")):
        if "product-formats-row__cell--unit-price" in (td.get("class") or "").split():
            break
        if i >= len(heads):
            raise PageParseError("variant row wider than its table header", url=url)
        cells.append(Cell(heads[i], text_of(td) or "", td.get("data-label")))
    if not cells or not cells[0].text:
        raise PageParseError("variant row without reference", url=url)
    sold_cell = next((c for c in cells if c.label == SOLD_BY), None)
    info_cell = next((c for c in cells if c.header == "Info"), None)
    return Row(
        ref=cells[0].text,
        idm=attr(tr, "data-idm"),
        row_id=tr.get("id"),
        unavailable="unavailable" in (tr.get("class") or "").split(),
        table_index=table_index,
        group=group,
        price_header=price_header,
        cells=cells[1:],
        sold=_int(sold_cell.text) if sold_cell else None,
        sold_label=sold_cell.header if sold_cell else None,
        nbc=_int(tr.get("data-nbparconditionnement")),
        nbp=_int(tr.get("data-nbparpalette")),
        tarifs=_breakpoints(tr.get("data-tarifs"), url),
        # td.text, not text_of: the tier header sits in a <span> after the price, and it must not join the number
        visible=[parse_decimal(td.text) for td in tr.cssselect("td.product-formats-row__cell--unit-price")],
        tier_labels=tier_labels,
        info=info_cell.text if info_cell else None,
    )


def _int(value: str | None) -> int | None:
    return int(value) if value is not None and value.strip().isdigit() else None


def _breakpoints(raw: str | None, url: str) -> list[tuple[int, int, Decimal]] | None:
    if not raw:
        return None
    try:
        items = json.loads(raw, parse_float=Decimal)
        return [(int(item["mi"]), int(item["ma"]), Decimal(str(item["mo"]))) for item in items]
    except (ValueError, TypeError, KeyError) as exc:
        raise PageParseError("unreadable data-tarifs", url=url) from exc


def attributes_of(row: Row, mapping: dict[str, list[str]]) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    """Every property of the row (raw, with its dimension group) and the canonical normalized values.

    A column of a dimension group is fed to the normalization twice: under its bare header ("Longueur (cm)") and
    under the group-qualified label ("Dimensions intérieures | Longueur (cm)"), so the mapping can name either.
    Ranges ("18,5 - 9") and free text ("de 6 à 14,5") stay raw: they must never provide a normalized number.
    A pallet quantity missing from the table is taken from ``data-nbparpalette``, which equals the "Palette de"
    cell wherever both exist.
    """
    cells = list(row.cells)
    if row.nbp and not any(cell.label == PALLET for cell in cells):
        cells.append(Cell(PALLET, str(row.nbp), PALLET))
    attributes: list[dict[str, Any]] = []
    usable: list[dict[str, Any]] = []
    for cell in cells:
        if cell.label == PALLET and cell.text in ("", "0"):
            continue  # no pallet quantity
        name = cell.label if cell.label in (SOLD_BY, PALLET) else cell.header
        group = row.group if "(" in name else None
        attribute = build_attribute(group, name, cell.text)
        attributes.append(attribute)
        if attribute.get("empty") or (attribute.get("unit") and attribute.get("numeric_value") is None):
            continue
        usable.append(attribute)
        if group:
            usable.append({**attribute, "label": f"{group} | {name}"})
    return attributes, build_normalized_attributes(usable, mapping)


def title_of(name: str, row: Row) -> str:
    """Family name + the variant's own dimensions, colour, quality and info. The variant has no name of its own,
    and the matching engine reads the title (dimensions, flute, colour)."""
    values = {fold(cell.header): cell.text for cell in row.cells}
    info = "" if FOOTNOTE.match(row.info or "") else (row.info or "")
    title = clean_text(name) or ""
    for part in (values.get("dimensions"), values.get("couleur"), values.get("qualite"), info):
        if part and fold(part) not in fold(title):
            title = f"{title} {part}"
    return clean_text(title) or ""

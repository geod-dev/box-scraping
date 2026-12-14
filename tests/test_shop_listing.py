"""Shop listings: a scraped product turned into what the shop shows, the status and price an
export writes, and the stock read from the supplier's answer (no database, no shop)."""

from __future__ import annotations

from decimal import Decimal

from competitor_catalog.db.models import ApiPriceObservation, Product
from competitor_catalog.services.shop_export import ShopExportOptions, Terms, terms
from competitor_catalog.services.shop_stock import available_quantity
from competitor_catalog.shop.config import ShopConfig
from competitor_catalog.shop.listing import (
    CategoryNode,
    build_listing,
    characteristics_of,
    collections_of,
    description_html,
    placeholder_price,
    weight_kg,
)
from competitor_catalog.shop.model import Collection, Image, Price

VAT = Decimal(20)
PATH = [
    CategoryNode("https://x/cat-3", "Packaging et Machines d'emballage"),
    CategoryNode("https://x/sub-1", "Caisses Carton & Palettes"),
    CategoryNode("https://x/plp-2", "Caisse Carton Ondulé"),
]


def antalis_product(**overrides) -> Product:
    values = dict(
        catalog_reference="503623",
        title="Caisse carton à fond automatique 305 x 215 x 80/170 mm",
        description="Caisse carton, paquet de 10 pièces",
        long_description="La caisse multi-hauteur.\nRainurage tous les centimètres <facile>.",
        brand="Sans marque",
        url="https://www.antalis.fr/eshop/x/sku-503623",
        images=[
            {"url": "https://www.antalis.fr/img/b.jpg", "position": 1, "alt": "vue 2"},
            {"url": "https://www.antalis.fr/img/a.jpg", "position": 0},
        ],
        attributes=[
            {"label": "Longueur (mm)", "value": "305", "numeric_value": 305, "source": "characteristics"},
            {"label": "Quantité sur palette", "value": "1280.0", "numeric_value": 1280, "source": "characteristics"},
            {"label": "Couleur", "value": "Brun", "source": "characteristics"},
            {"label": "Couleur", "value": "brun", "source": "technical_information"},  # duplicate
            {"label": "Recyclable", "value": None, "empty": True, "source": "characteristics"},
            {"label": "Picto", "value": "x", "source": "pictogram"},
            {"label": "Grammage", "value": "1.5", "numeric_value": 1.5, "source": "characteristics"},
        ],
        extra={
            "documents": [
                {"url": "https://www.antalis.fr/pdf/TS_503623.pdf", "title": "Fiche technique 503623"},
                {"url": "https://www.antalis.fr/page.html", "title": "not a pdf"},
            ],
            "price_unit": {"desc": "unité(s)", "unitCode": "ST", "minOrderQty": 10.0, "step": 10.0},
            "weight_text": "(201 g )",
        },
    )
    values.update(overrides)
    return Product(**values)


def test_weight_and_placeholder_price():
    assert weight_kg("(201 g )") == 0.201
    assert weight_kg("1,5 kg") == 1.5
    assert weight_kg("poids inconnu") is None and weight_kg(None) is None
    excl = [{"price": Decimal("0.81"), "price_unit_quantity": Decimal(1), "tax_mode": "excl_tax"}]
    assert placeholder_price(excl, VAT) == Decimal("0.8100")
    per_thousand = [{"price": Decimal("92.35"), "price_unit_quantity": Decimal(1000), "tax_mode": "excl_tax"}]
    assert placeholder_price(per_thousand, VAT) == Decimal("0.0924")
    incl = [{"price": Decimal("12"), "price_unit_quantity": None, "tax_mode": "incl_tax"}]
    assert placeholder_price(incl, VAT) == Decimal("10.0000")
    assert placeholder_price([{"price": None}], VAT) is None and placeholder_price([], VAT) is None


def test_characteristics_keep_the_values_once_in_page_order():
    assert characteristics_of(antalis_product()) == (
        ("Longueur (mm)", "305"),
        ("Quantité sur palette", "1280"),
        ("Couleur", "Brun"),
        ("Grammage", "1,5"),
    )


def test_collections_follow_the_path_below_the_skipped_levels():
    assert collections_of(PATH, 1) == (
        Collection("caisses-carton-palettes", "Caisses Carton & Palettes"),
        Collection("caisses-carton-palettes-caisse-carton-ondule", "Caisse Carton Ondulé"),
    )
    assert collections_of(PATH, 3) == () and collections_of([], 0) == ()


def test_build_listing_maps_everything_the_scraper_knows():
    config = ShopConfig(enabled=True, category_skip_levels=1, sku_prefix="A-")
    observations = [{"price": Decimal("0.81"), "tax_mode": "excl_tax"}]
    listing = build_listing(antalis_product(), PATH, observations, config, vat_percent=VAT)

    assert (listing.reference, listing.sku) == ("503623", "A-503623")
    assert listing.title == "Caisse carton à fond automatique 305 x 215 x 80/170 mm"
    assert listing.paragraphs == ("La caisse multi-hauteur.", "Rainurage tous les centimètres <facile>.")
    assert listing.vendor is None  # "Sans marque"
    assert listing.product_type == "Caisse Carton Ondulé" and len(listing.collections) == 2
    assert listing.images == (  # page order; the title replaces a missing alt text
        Image("https://www.antalis.fr/img/a.jpg", listing.title),
        Image("https://www.antalis.fr/img/b.jpg", "vue 2"),
    )
    assert [d.url for d in listing.documents] == ["https://www.antalis.fr/pdf/TS_503623.pdf"]  # PDF only
    assert (listing.sales_unit, listing.min_quantity, listing.quantity_step) == ("unité", 10, 10)
    assert listing.weight_kg == 0.201 and listing.placeholder_price == Price(Decimal("0.8100"), Decimal("0.9720"))
    assert listing.source_url == "https://www.antalis.fr/eshop/x/sku-503623"

    no_sheets = build_listing(antalis_product(), PATH, [], ShopConfig(upload_documents=False), vat_percent=VAT)
    assert no_sheets.documents == () and no_sheets.placeholder_price is None


def test_brand_and_odd_sales_unit():
    product = antalis_product(brand="Siat", extra={"price_unit": {"minOrderQty": 0.5}}, images=[], attributes=[])
    listing = build_listing(product, [], [], ShopConfig(), vat_percent=VAT)
    assert listing.vendor == "Siat" and listing.product_type is None and listing.collections == ()
    assert (listing.sales_unit, listing.min_quantity, listing.quantity_step) == (None, 1, 1)  # 0.5 is no count


def test_description_is_escaped_html():
    listing = build_listing(antalis_product(description="Court <b>"), [], [], ShopConfig(), vat_percent=VAT)
    html = description_html(listing, [("https://cdn/a.pdf?x=1&y=2", "Fiche")])
    assert html.startswith("<p><strong>Court &lt;b&gt;</strong></p>")
    assert "<p>Rainurage tous les centimètres &lt;facile&gt;.</p>" in html
    assert "<tr><th>Grammage</th><td>1,5</td></tr>" in html
    assert '<a href="https://cdn/a.pdf?x=1&amp;y=2" target="_blank" rel="noopener">Fiche</a>' in html
    bare = build_listing(
        antalis_product(description=None, long_description=None, attributes=[]), [], [], ShopConfig(), vat_percent=VAT
    )
    assert description_html(bare) == ""


def test_terms_never_publish_a_product_without_price():
    priced = build_listing(antalis_product(), [], [{"price": Decimal("1")}], ShopConfig(), vat_percent=VAT)
    unpriced = build_listing(antalis_product(), [], [], ShopConfig(), vat_percent=VAT)
    plain, publish = ShopExportOptions(), ShopExportOptions(activate=True)
    placeholder = Price(Decimal("1.0000"), Decimal("1.2000"))

    update_prices = ShopExportOptions(update_prices=True)
    assert terms(priced, is_new=True, options=plain) == Terms("draft", placeholder)
    assert terms(priced, is_new=False, options=plain) == Terms(None, None)  # the shop owns them
    assert terms(priced, is_new=False, options=update_prices) == Terms(None, placeholder)
    assert terms(priced, is_new=False, options=publish) == Terms("active", None)
    assert terms(unpriced, is_new=True, options=publish) == Terms("draft", None)
    assert terms(unpriced, is_new=False, options=publish) == Terms(None, None)


def answer(available: str | None = None, error_code: str | None = None, lines=()) -> ApiPriceObservation:
    """``lines``: (quantity, date) of the availability lines."""
    details = {"availability": [{"available_qty": q, "available_date": d} for q, d in lines]}
    return ApiPriceObservation(available=available, error_code=error_code, details=details)


def test_available_quantity_from_the_supplier_answer():
    assert available_quantity(answer("Y"), 1000) == 1000  # the asked quantity is confirmed, not the level
    tomorrow, later = "2026-12-10T00:00:00+00:00", "2027-01-11T00:00:00+00:00"
    # partial: what comes on the requested date, not what comes later (real answer of 586485)
    assert available_quantity(answer("P", lines=[("0", tomorrow), ("18", later)]), 1000) == 0
    assert available_quantity(answer("P", lines=[("12", tomorrow), ("3.5", tomorrow), ("40", later)]), 1000) == 15
    assert available_quantity(answer("N"), 1000) == 0
    assert available_quantity(answer(error_code="0016"), 1000) == 0  # product not available
    assert available_quantity(answer(error_code="0001"), 1000) is None  # the API failed: unknown
    assert available_quantity(answer(), 1000) is None and available_quantity(None, 1000) is None

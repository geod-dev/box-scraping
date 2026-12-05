"""Shop export: mapping of a scraped product to Shopware records (no database, no shop)."""

from __future__ import annotations

from datetime import UTC, datetime
from decimal import Decimal

from competitor_catalog.db.models import Product
from competitor_catalog.services.shop_export import (
    CategoryNode,
    ShopContext,
    ShopExportConfig,
    build_export,
    description_html,
    placeholder_price,
    properties_of,
    weight_kg,
)
from competitor_catalog.shopware import stable_id

CTX = ShopContext(
    currency_id="cur",
    tax_id="tax20",
    tax_rate=Decimal(20),
    sales_channel_id="sc",
    navigation_category_id="root",
    product_media_folder_id="folder",
    delivery_time_1_2_days_id="dt",
)
NOW = datetime(2026, 12, 6, tzinfo=UTC)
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
            {"url": "https://www.antalis.fr/img/a.jpg", "position": 0, "alt": "vue 1"},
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
        normalized_attributes={"length_mm": 305, "width_mm": 215, "height_mm": 170},
        extra={
            "documents": [
                {"url": "https://www.antalis.fr/pdf/TS_503623.pdf", "title": "Fiche technique 503623"},
                {"url": "https://www.antalis.fr/page.html", "title": "not a pdf"},
            ],
            "price_unit": {"desc": "unité", "unitCode": "ST", "minOrderQty": 10.0, "step": 10.0},
            "weight_text": "(201 g )",
            "availability": "Livraison en 24/48H",
        },
    )
    values.update(overrides)
    return Product(**values)


def test_weight_and_placeholder_price():
    assert weight_kg("(201 g )") == 0.201
    assert weight_kg("1,5 kg") == 1.5
    assert weight_kg("poids inconnu") is None and weight_kg(None) is None
    excl = [{"price": Decimal("0.81"), "price_unit_quantity": Decimal(1), "tax_mode": "excl_tax"}]
    assert placeholder_price(excl, Decimal(20)) == Decimal("0.8100")
    per_thousand = [{"price": Decimal("92.35"), "price_unit_quantity": Decimal(1000), "tax_mode": "excl_tax"}]
    assert placeholder_price(per_thousand, Decimal(20)) == Decimal("0.0924")
    incl = [{"price": Decimal("12"), "price_unit_quantity": None, "tax_mode": "incl_tax"}]
    assert placeholder_price(incl, Decimal(20)) == Decimal("10.0000")
    assert placeholder_price([], Decimal(20)) is None


def test_properties_keep_characteristics_with_a_value_once():
    assert properties_of(antalis_product()) == [
        ("Longueur (mm)", "305"),
        ("Quantité sur palette", "1280"),
        ("Couleur", "Brun"),
        ("Grammage", "1,5"),
    ]


def test_description_is_escaped_html_with_document_links():
    html = description_html("Court <b>", "Ligne 1\n\nLigne 2", [("https://shop/m/a.pdf?x=1&y=2", "Fiche")])
    assert html.startswith("<p><strong>Court &lt;b&gt;</strong></p>")
    assert "<p>Ligne 1</p>\n<p>Ligne 2</p>" in html
    assert '<a href="https://shop/m/a.pdf?x=1&amp;y=2" target="_blank" rel="noopener">Fiche</a>' in html
    assert description_html(None, None, []) == ""


def test_build_export_maps_everything_the_scraper_knows():
    config = ShopExportConfig(enabled=True, category_skip_levels=1, product_number_prefix="A-")
    export = build_export(
        antalis_product(), PATH, [{"price": Decimal("0.81"), "tax_mode": "excl_tax"}], CTX, config, exported_at=NOW
    )
    p = export.product
    assert export.product_id == stable_id("product", "503623") == p["id"]
    assert p["productNumber"] == "A-503623" and p["taxId"] == "tax20"
    assert p["minPurchase"] == 10 and p["purchaseSteps"] == 10
    assert p["packUnit"] == "unité" and p["packUnitPlural"] == "unités"
    assert p["weight"] == 0.201 and (p["length"], p["width"], p["height"]) == (305, 215, 170)
    assert p["deliveryTimeId"] == "dt"
    assert p["manufacturerId"] is None and export.manufacturer is None  # "Sans marque"
    assert p["customFields"]["antalis_reference"] == "503623"
    assert p["visibilities"][0]["salesChannelId"] == "sc"
    # the top level is skipped; the others are chained under the navigation root
    assert [c["name"] for c in export.categories] == ["Caisses Carton & Palettes", "Caisse Carton Ondulé"]
    assert export.categories[0]["parentId"] == "root"
    assert export.categories[1]["parentId"] == export.categories[0]["id"]
    assert p["categories"] == [{"id": export.categories[1]["id"]}]
    assert len(export.property_groups) == 4 and len(p["properties"]) == 4
    # images in page order, deterministic ids and readable file names; only PDF documents
    assert [m.url for m in export.images] == ["https://www.antalis.fr/img/a.jpg", "https://www.antalis.fr/img/b.jpg"]
    assert export.images[0].media_id == stable_id("media", "https://www.antalis.fr/img/a.jpg")
    assert export.images[0].file_name == "caisse-carton-a-fond-automatique-305-x-215-x-80-170-mm-503623-1"
    assert [(f.file_name, f.extension, text) for f, text in export.documents] == [
        ("fiche-technique-503623-1", "pdf", "Fiche technique 503623")
    ]
    assert export.placeholder_price == Decimal("0.8100")
    # same data, same ids: exporting again updates the same records
    again = build_export(antalis_product(), PATH, [], CTX, config, exported_at=NOW)
    assert again.product_id == export.product_id and again.categories == export.categories


def test_brand_and_missing_sales_unit():
    product = antalis_product(brand="Siat", extra={"price_unit": {"minOrderQty": 0.5}}, images=[], attributes=[])
    export = build_export(product, [], [], CTX, ShopExportConfig(enabled=True), exported_at=NOW)
    assert export.manufacturer == {"id": stable_id("manufacturer", "siat"), "name": "Siat"}
    assert export.product["minPurchase"] == 1 and export.product["purchaseSteps"] == 1  # 0.5 is not a count
    assert export.product["deliveryTimeId"] is None and export.product["categories"] == []
    assert export.placeholder_price is None

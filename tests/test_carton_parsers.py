"""carton.fr adapter tests on saved pages (no network): URLs, classification, plan, families, variants, prices."""

from __future__ import annotations

import re
from decimal import Decimal

import pytest
from lxml.html import tostring

from competitor_catalog.core.adapter import load_adapter
from competitor_catalog.core.config import load_competitor_config
from competitor_catalog.core.errors import PageParseError, UnexpectedPageError
from competitor_catalog.core.html import parse_html
from competitor_catalog.core.types import PageKind, PriceBasis, TaxMode
from competitor_catalog.settings import DEFAULT_COMPETITOR_CONFIG_DIR
from tests.conftest import FIXTURES, fixture_text, make_page

WEB = "https://www.carton.fr"
PLAN = f"{WEB}/plan-du-site"
CARTON_DIR = FIXTURES / "carton"

PRODUCT_URLS = {
    "product_rabats_simple_cannelure.html": f"{WEB}/boite-en-carton-a-rabats-simple-cannelure/pr",
    "product_rabats_simple_cannelure_upper.html": f"{WEB}/boite-en-carton-a-rabats-simple-cannelure/PR",
    "product_format_long_row_without_data.html": (
        f"{WEB}/boite-en-carton-format-long-a-grande-ouverture-double-cannelure/pr"
    ),
    "product_bouteilles_partial_unavailable.html": f"{WEB}/boite-d-expedition-pour-bouteilles/pr",
    "product_cutter_with_crosssell.html": f"{WEB}/cutter-a-lame-retractable/pr",
    "product_cutter_securite_with_crosssell.html": f"{WEB}/cutter-de-securite-fiskars-pro/pr",
    "product_lames_plan_only.html": f"{WEB}/lames-pour-cutter-fiskars/pr",
    "product_gaine_two_tables.html": f"{WEB}/gaine-filet-de-protection-en-mousse/pr",
    "product_film_two_tables.html": f"{WEB}/film-etirable-manuel-mini-bobine/pr",
    "product_sachet_zip_price_per_pack.html": f"{WEB}/sachet-plastique-transparent-a-fermeture-zip/pr",
    "product_pochettes_price_per_box.html": f"{WEB}/pochettes-porte-documents-adhesive-transparente/pr",
    "product_papier_de_soie_unavailable.html": f"{WEB}/papier-de-soie/pr",
    "product_enveloppe_kraft_tiers_below_pack.html": (
        f"{WEB}/enveloppe-d-expedition-en-papier-kraft-avec-rabat-adhesif/pr"
    ),
    "product_couverture_single_variant.html": f"{WEB}/couverture-de-protection/pr",
    "product_alveole_accent_slug.html": f"{WEB}/papier-alv%C3%A9ole-en-boite-distributrice/pr",
    "product_marqueur_pack_of_12.html": f"{WEB}/marqueur-permanent/pr",
    "product_palettisable_info_first.html": f"{WEB}/boite-en-carton-palettisable/pr",
    "product_hauteur_variable_ranges.html": (f"{WEB}/boite-en-carton-a-rabats-a-hauteur-variable-double-cannelure/pr"),
}

FAMILY_URLS = {
    "family_top_cartons.html": f"{WEB}/cartons/f",
    "family_top_cartons_slash.html": f"{WEB}/cartons/f/",
    "family_sub_cutter.html": f"{WEB}/cutter/f",
    "family_empty_etiquettes_autocollantes.html": f"{WEB}/etiquettes-autocollantes/f",
    "family_empty_semi_automatique.html": (f"{WEB}/boite-en-carton-a-rabats-avec-fond-semi-automatique-sans-adhesif/f"),
    "family_sub_palettisable.html": f"{WEB}/boite-en-carton-palettisable/f",
}

TOP_CATEGORY_URLS = [
    f"{WEB}/{slug}/f"
    for slug in (
        "cartons",
        "enveloppes",
        "sachets",
        "protection",
        "adhesifs",
        "etiquettes",
        "palettisation",
        "accessoires",
    )
]
PLAN_PRODUCT_COUNTS = {  # product links under each plan top, plan DOM order
    "cartons": 25,
    "enveloppes": 7,
    "sachets": 3,
    "protection": 13,
    "adhesifs": 13,
    "etiquettes": 1,
    "palettisation": 4,
    "accessoires": 8,
}


@pytest.fixture(scope="module")
def adapter():
    return load_adapter(load_competitor_config(DEFAULT_COMPETITOR_CONFIG_DIR, "carton_fr"))


def page(name: str, url: str):
    return make_page(fixture_text(f"carton/{name}"), url)


def product(name: str):
    return page(name, PRODUCT_URLS[name])


def family(name: str):
    return page(name, FAMILY_URLS[name])


def tiers(item) -> list[tuple]:
    """(min_quantity, max_quantity exclusive or None, price) of a ProductData or ProductPricePage."""
    return [
        (
            int(t.min_quantity),
            None if t.max_quantity is None else int(t.max_quantity),
            t.price,
        )
        for t in item.prices.tiers
    ]


def only(adapter, name: str):
    """The single variant of a one-variant product page."""
    products = adapter.parse_products(product(name))
    assert len(products) == 1
    return products[0]


def by_ref(products) -> dict:
    return {p.catalog_reference: p for p in products}


# ---------------------------------------------------------------- URLs
@pytest.mark.parametrize(
    ("url", "expected"),
    [
        (f"{WEB}/papier-alvéole-en-boite-distributrice/pr", f"{WEB}/papier-alv%C3%A9ole-en-boite-distributrice/pr"),
        (
            f"{WEB}/papier-alv%C3%A9ole-en-boite-distributrice/pr",
            f"{WEB}/papier-alv%C3%A9ole-en-boite-distributrice/pr",
        ),
        (
            "HTTPS://WWW.CARTON.FR/PAPIER-ALV%c3%a9OLE-EN-BOITE-DISTRIBUTRICE/PR/",
            f"{WEB}/papier-alv%C3%A9ole-en-boite-distributrice/pr",
        ),
        (f"{WEB}/boite-en-carton-a-rabats-simple-cannelure/PR", f"{WEB}/boite-en-carton-a-rabats-simple-cannelure/pr"),
        (f"{WEB}/Cartons/f/?utm_source=x#a", f"{WEB}/cartons/f"),
        (f"{WEB}/", f"{WEB}/"),
        (PLAN, PLAN),
    ],
)
def test_normalize_url(adapter, url, expected):
    assert adapter.normalize_url(url) == expected


def test_config_root_is_the_plan(adapter):
    assert [adapter.normalize_url(u) for u in adapter.config.root_urls] == [PLAN]


def test_every_url_type_is_in_scope(adapter):
    assert adapter.is_in_scope(f"{WEB}/cutter/f", [f"{WEB}/accessoires/f"], {PLAN}) is True


# ---------------------------------------------------------------- classification
def test_classify_catalog_pages(adapter):
    assert adapter.classify(page("plan.html", PLAN)) is PageKind.LISTING
    for name in FAMILY_URLS:
        assert adapter.classify(family(name)) is PageKind.LISTING, name
    for name in PRODUCT_URLS:
        assert adapter.classify(product(name)) is PageKind.PRODUCT, name


def test_fixture_directory_matches_the_product_table():
    on_disk = {p.name for p in CARTON_DIR.glob("product_*.html")}
    assert on_disk == set(PRODUCT_URLS)


@pytest.mark.parametrize(
    ("name", "url"),
    [
        ("cms_promotions.html", f"{WEB}/promotions-cartons/c"),
        ("home.html", f"{WEB}/"),
        ("scrapedo_502_rotation_failed.json", f"{WEB}/xxx-inexistant/pr"),
    ],
)
def test_non_catalog_pages_are_rejected(adapter, name, url):
    with pytest.raises(UnexpectedPageError):
        adapter.classify(page(name, url))
    with pytest.raises(UnexpectedPageError):
        adapter.parse_listing(page(name, url))


def test_truncated_product_page_is_rejected(adapter):
    text = fixture_text("carton/product_rabats_simple_cannelure.html")
    truncated = make_page(text[: text.index("</html>")], PRODUCT_URLS["product_rabats_simple_cannelure.html"])
    with pytest.raises(UnexpectedPageError):
        adapter.classify(truncated)
    with pytest.raises(UnexpectedPageError):
        adapter.parse_products(truncated)


# ---------------------------------------------------------------- plan
def test_plan_lists_the_whole_catalog(adapter):
    listing = adapter.parse_listing(page("plan.html", PLAN))
    assert listing.category is None
    assert len(listing.child_category_urls) == 40
    assert listing.child_category_urls[:8] == TOP_CATEGORY_URLS
    assert all(url.endswith("/f") for url in listing.child_category_urls)
    assert len(set(listing.child_category_urls)) == 40
    assert "https://www.carton.fr/etiquettes-autocollantes/f" in listing.child_category_urls
    assert (
        "https://www.carton.fr/boite-en-carton-a-rabats-avec-fond-semi-automatique-sans-adhesif/f"
        in listing.child_category_urls
    )
    assert listing.expected_item_count is None


def test_plan_product_links(adapter):
    listing = adapter.parse_listing(page("plan.html", PLAN))
    urls = [link.url for link in listing.product_links]
    assert len(urls) == 74
    assert len(set(urls)) == 74
    assert all(link.reference is None for link in listing.product_links)
    assert f"{WEB}/lames-pour-cutter-fiskars/pr" in urls
    assert f"{WEB}/papier-alv%C3%A9ole-en-boite-distributrice/pr" in urls


def test_plan_product_count_per_top(adapter):
    doc = parse_html(fixture_text("carton/plan.html"))
    counts: dict[str, int] = {}
    current: str | None = None
    for element in doc.cssselect("main h2 > a[href$='/f'], main li > a[href$='/pr']"):
        href = adapter.normalize_url(element.get("href"))
        if element.getparent().tag == "h2":
            current = href.rsplit("/", 2)[-2]
            counts[current] = 0
        else:
            assert current is not None
            counts[current] += 1
    assert counts == PLAN_PRODUCT_COUNTS
    assert sum(counts.values()) == 74


# ---------------------------------------------------------------- families
def test_top_family(adapter):
    listing = adapter.parse_listing(family("family_top_cartons.html"))
    category = listing.category
    assert category.name == "Cartons"
    assert category.kind == "top_family"
    assert [ref.url for ref in category.ancestors] == [f"{WEB}/"]
    assert category.ancestors[0].name == "Accueil"
    assert len(listing.product_links) == 25
    assert listing.expected_item_count == 25
    assert listing.child_category_urls == []
    assert listing.warnings == []


def test_family_slash_is_the_same_category(adapter):
    category = adapter.parse_listing(family("family_top_cartons_slash.html")).category
    assert category.url == f"{WEB}/cartons/f"


def test_sub_family(adapter):
    listing = adapter.parse_listing(family("family_sub_cutter.html"))
    category = listing.category
    assert category.name == "Cutters"
    assert category.kind == "sub_family"
    assert [ref.url for ref in category.ancestors] == [f"{WEB}/", f"{WEB}/accessoires/f"]
    urls = {link.url for link in listing.product_links}
    assert urls == {f"{WEB}/cutter-a-lame-retractable/pr", f"{WEB}/cutter-de-securite-fiskars-pro/pr"}
    assert len(listing.product_links) == 2
    assert listing.expected_item_count == 2
    assert f"{WEB}/lames-pour-cutter-fiskars/pr" not in urls


def test_empty_sub_family_etiquettes(adapter):
    listing = adapter.parse_listing(family("family_empty_etiquettes_autocollantes.html"))
    assert listing.category.name == "Etiquettes autocollantes"
    assert listing.product_links == []
    assert listing.expected_item_count == 0
    assert listing.category.ancestors[-1].url == f"{WEB}/etiquettes/f"


def test_empty_sub_family_semi_automatique(adapter):
    listing = adapter.parse_listing(family("family_empty_semi_automatique.html"))
    assert listing.category.name == "Boite en carton avec fond semi-automatique"
    assert listing.product_links == []
    assert listing.expected_item_count == 0
    assert listing.category.ancestors[-1].url == f"{WEB}/cartons/f"


def test_sub_family_with_one_product(adapter):
    listing = adapter.parse_listing(family("family_sub_palettisable.html"))
    assert len(listing.product_links) == 1
    assert listing.expected_item_count == 1


def test_family_without_lead_is_an_error_not_an_empty_family(adapter):
    text = fixture_text("carton/family_top_cartons.html")
    without_lead = re.sub(r'<div class="page-header__lead">.*?</div>', "", text, count=1, flags=re.DOTALL)
    assert without_lead != text
    with pytest.raises(UnexpectedPageError):
        adapter.parse_listing(make_page(without_lead, FAMILY_URLS["family_top_cartons.html"]))


def test_family_whose_lead_announces_more_products_is_flagged(adapter):
    text = fixture_text("carton/family_top_cartons.html")
    announcing_26 = text.replace("25 références en stock", "26 références en stock", 1)
    assert announcing_26 != text
    listing = adapter.parse_listing(make_page(announcing_26, FAMILY_URLS["family_top_cartons.html"]))
    assert len(listing.product_links) == 25
    assert listing.expected_item_count == 26
    assert any("lead announces 26" in warning for warning in listing.warnings)


# ---------------------------------------------------------------- variants: rabats simple cannelure
def test_multi_variant_listing_of_rabats_simple(adapter):
    products = adapter.parse_products(product("product_rabats_simple_cannelure.html"))
    assert len(products) == 17
    assert all(p.url == f"{WEB}/boite-en-carton-a-rabats-simple-cannelure/pr" for p in products)
    refs = [p.catalog_reference for p in products]
    assert refs[0] == "CBS161211"
    assert refs[-1] == "CBS805040"
    assert len(set(refs)) == 17
    assert {int(p.extra["pieces_per_site_unit"]) for p in products} == {1}
    assert {p.extra["order_step"] for p in products} == {10, 20, 25}
    assert not any(p.extra["available"] is False for p in products)


def test_variant_cbs161211(adapter):
    variant = by_ref(adapter.parse_products(product("product_rabats_simple_cannelure.html")))["CBS161211"]
    assert variant.external_id == "e011be00-c3af-490b-a2fb-3433f19fa120"
    assert variant.title == "Boite en carton à rabats simple cannelure 16 x 12 x 11 cm simple cannelure B"
    assert variant.description == "BAL (1)"
    assert variant.normalized_attributes == {
        "inner_length_mm": 160,
        "inner_width_mm": 120,
        "inner_height_mm": 110,
        "quality_code": "simple cannelure B",
        "bundle_quantity": 25,
        "pallet_quantity": 5200,
    }
    assert variant.category.url == f"{WEB}/boite-en-carton-a-rabats/f"
    assert variant.category.name == "Boite en carton à rabats"
    assert [ref.url for ref in variant.breadcrumb] == [
        f"{WEB}/",
        f"{WEB}/cartons/f",
        f"{WEB}/boite-en-carton-a-rabats/f",
    ]
    assert len(variant.images) == 5
    assert variant.images[0]["url"] == (
        f"{WEB}/boite-en-carton-a-rabats-simple-cannelure/xl_01aa/ph_6de0ac65-cc41-4151-a9ad-6e5c770dd7b0"
    )
    assert tiers(variant) == [
        (25, 100, Decimal("0.31")),
        (100, 200, Decimal("0.28")),
        (200, 500, Decimal("0.24")),
        (500, None, Decimal("0.19")),
    ]
    prices = variant.prices
    assert prices.price_found is True
    assert {t.tax_mode for t in prices.tiers} == {TaxMode.EXCL_TAX}
    assert {t.price_basis for t in prices.tiers} == {PriceBasis.UNIT}
    assert {t.currency for t in prices.tiers} == {"EUR"}
    assert {t.price_unit_quantity for t in prices.tiers} == {Decimal(1)}
    assert prices.metadata["availability"] == "in_stock"


def test_upper_case_pr_request_is_the_same_family(adapter):
    products = adapter.parse_products(
        page("product_rabats_simple_cannelure_upper.html", PRODUCT_URLS["product_rabats_simple_cannelure_upper.html"])
    )
    assert {p.url for p in products} == {f"{WEB}/boite-en-carton-a-rabats-simple-cannelure/pr"}
    assert [p.catalog_reference for p in products] == [
        p.catalog_reference for p in adapter.parse_products(product("product_rabats_simple_cannelure.html"))
    ]


# ---------------------------------------------------------------- dimension ranges
def test_height_range_is_not_a_number(adapter):
    variant = by_ref(adapter.parse_products(product("product_hauteur_variable_ranges.html")))["CVE30201525"]
    assert variant.normalized_attributes["inner_length_mm"] == 300
    assert variant.normalized_attributes["inner_width_mm"] == 200
    assert "inner_height_mm" not in variant.normalized_attributes
    raw = [a for a in variant.attributes if a.get("value") == "15-25"]
    assert raw, "the range cell is kept as raw text"


def test_envelope_gusset_range_is_kept_raw(adapter):
    variant = by_ref(adapter.parse_products(product("product_enveloppe_kraft_tiers_below_pack.html")))["EXK23354"]
    assert any(a.get("value") == "0-4" for a in variant.attributes), "the soufflet range is kept as raw text"
    assert not any(a.get("numeric_value") == 0 for a in variant.attributes if a.get("value") == "0-4")


# ---------------------------------------------------------------- unavailable variants
def test_unavailable_single_variant_keeps_its_tiers(adapter):
    variant = only(adapter, "product_papier_de_soie_unavailable.html")
    assert variant.catalog_reference == "PPS50751"
    assert variant.prices.metadata["availability"] == "unavailable"
    assert variant.extra["available"] is False
    assert tiers(variant) == [(480, None, Decimal("0.04"))]
    assert len(variant.prices.metadata["site_tiers"]) == 4
    assert any("3 tier(s) below the minimum order quantity 480" in w for w in variant.prices.warnings)


def test_partially_unavailable_bottles_page(adapter):
    products = adapter.parse_products(product("product_bouteilles_partial_unavailable.html"))
    assert len(products) == 6
    unavailable = {p.catalog_reference for p in products if not p.extra["available"]}
    assert unavailable == {"CHX756B", "CHX7512B"}
    assert {p.extra["order_step"] for p in products} == {5, 10}
    variants = by_ref(products)
    assert variants["CHX751"].title.endswith("Boite d’expédition 1 bouteille 75 cl")  # curly apostrophe, from the site
    assert variants["CHX751"].normalized_attributes["inner_length_mm"] == 150
    assert variants["CHX751"].normalized_attributes["inner_width_mm"] == 150
    assert variants["CHX751"].normalized_attributes["inner_height_mm"] == 410
    assert tiers(variants["CHX751"]) == [
        (5, 100, Decimal("2.60")),
        (100, 200, Decimal("2.54")),
        (200, 500, Decimal("2.44")),
        (500, None, Decimal("2.31")),
    ]


# ---------------------------------------------------------------- row without data attributes
def test_row_without_data_attributes_is_rebuilt_from_the_table(adapter):
    variants = by_ref(adapter.parse_products(product("product_format_long_row_without_data.html")))
    assert len(variants) == 3
    rebuilt = variants["CLH1303030"]
    assert rebuilt.external_id is None
    assert rebuilt.extra["available"] is False
    assert tiers(rebuilt) == [
        (10, 100, Decimal("11.50")),
        (100, 200, Decimal("10.81")),
        (200, 500, Decimal("9.89")),
        (500, None, Decimal("8.97")),
    ]
    assert any("rebuilt" in w for w in rebuilt.prices.warnings)
    assert rebuilt.normalized_attributes["bundle_quantity"] == 10
    assert rebuilt.normalized_attributes["pallet_quantity"] == 120
    for ref, first_tier in (("CLH1002535", Decimal("4.44")), ("CLH1203030", Decimal("6.53"))):
        sibling = variants[ref]
        assert sibling.external_id is not None
        assert tiers(sibling)[0] == (10, 100, first_tier)


# ---------------------------------------------------------------- cross-sell rows
def test_cross_sell_row_is_dropped_from_cutter(adapter):
    products = adapter.parse_products(product("product_cutter_with_crosssell.html"))
    assert [p.catalog_reference for p in products] == ["DUR18"]
    assert any("cross-sell rows ignored: DUL1810" in w for w in products[0].warnings)
    assert tiers(products[0]) == [
        (1, 2, Decimal("4.25")),
        (2, 5, Decimal("4.07")),
        (5, 10, Decimal("3.80")),
        (10, None, Decimal("3.42")),
    ]


def test_cross_sell_row_is_dropped_from_safety_cutter(adapter):
    products = adapter.parse_products(product("product_cutter_securite_with_crosssell.html"))
    assert [p.catalog_reference for p in products] == ["DUS19"]
    assert any("DUL1910" in w for w in products[0].warnings)


def test_blade_page_owns_its_blade_rows(adapter):
    products = adapter.parse_products(product("product_lames_plan_only.html"))
    assert [p.catalog_reference for p in products] == ["DUL1810", "DUL1910"]
    blade = by_ref(products)["DUL1810"]
    assert tiers(blade) == [
        (1, 2, Decimal("3.07")),
        (2, 5, Decimal("2.94")),
        (5, 10, Decimal("2.74")),
        (10, None, Decimal("2.47")),
    ]
    assert blade.external_id == "b1068be5-68f5-4516-8812-62d29e17644f"
    assert blade.category.url == f"{WEB}/cutter/f"


def test_cross_sell_rows_appear_once_across_the_three_pages(adapter):
    refs: list[str] = []
    for name in (
        "product_cutter_with_crosssell.html",
        "product_cutter_securite_with_crosssell.html",
        "product_lames_plan_only.html",
    ):
        refs += [p.catalog_reference for p in adapter.parse_products(product(name))]
    assert sorted(refs) == ["DUL1810", "DUL1910", "DUR18", "DUS19"]


# ---------------------------------------------------------------- two tables on one page
def test_gaine_page_reads_both_tables(adapter):
    variants = by_ref(adapter.parse_products(product("product_gaine_two_tables.html")))
    assert list(variants) == ["PGM7530", "PGM75500"]  # the second table's first cell is "prdcol-1": not an index
    first = variants["PGM7530"]
    assert first.extra["order_step"] == 200
    assert tiers(first) == [(200, 500, Decimal("0.32")), (500, None, Decimal("0.29"))]
    assert first.prices.warnings == ["2 tier(s) below the minimum order quantity 200 ignored (site JS pricing rule)"]
    second = variants["PGM75500"]
    assert second.extra["order_step"] == 2
    assert second.normalized_attributes["roll_length_m"] == 50
    assert tiers(second) == [
        (2, 100, Decimal("24.86")),
        (100, 200, Decimal("24.30")),
        (200, 500, Decimal("23.46")),
        (500, None, Decimal("22.31")),
    ]
    assert second.description == "housse de 2 rouleaux"


def test_film_page_has_two_tier_sets(adapter):
    variants = by_ref(adapter.parse_products(product("product_film_two_tables.html")))
    assert tiers(variants["LFM1015023T"]) == [
        (10, 11, Decimal("4.17")),
        (11, 31, Decimal("3.99")),
        (31, 71, Decimal("3.71")),
        (71, None, Decimal("3.33")),
    ]
    rolled = variants["LFM1215023T"]
    assert rolled.extra["order_step"] == 36
    assert tiers(rolled) == [
        (36, 37, Decimal("2.89")),
        (37, 109, Decimal("2.79")),
        (109, 253, Decimal("2.64")),
        (253, None, Decimal("2.45")),
    ]


# ---------------------------------------------------------------- price per pack / per box
def test_price_per_pack_is_divided_by_the_pack_size(adapter):
    variants = by_ref(adapter.parse_products(product("product_sachet_zip_price_per_pack.html")))
    assert len(variants) == 10
    bag = variants["SPS465"]
    assert bag.extra["order_step"] == 1
    assert bag.normalized_attributes["bundle_quantity"] == 100
    assert tiers(bag) == [
        (100, 200, Decimal("0.066")),
        (200, 500, Decimal("0.0612")),
        (500, 1000, Decimal("0.0539")),
        (1000, None, Decimal("0.044")),
    ]
    assert bag.prices.metadata["site_price_unit"] == "pack"
    assert bag.prices.metadata["pieces_per_site_unit"] == 100
    assert bag.prices.metadata["min_order_quantity"] == 100
    assert bag.extra["pallet_quantity_unit"] == "pack"
    assert bag.normalized_attributes["inner_width_mm"] == 40
    assert bag.normalized_attributes["inner_height_mm"] == 60
    assert bag.normalized_attributes["thickness_um"] == 50


def test_price_per_box_of_pouches(adapter):
    pouch = by_ref(adapter.parse_products(product("product_pochettes_price_per_box.html")))["LPS1612T"]
    assert tiers(pouch) == [
        (1000, 2000, Decimal("0.03681")),
        (2000, 5000, Decimal("0.03519")),
        (5000, 10000, Decimal("0.03276")),
        (10000, None, Decimal("0.02945")),
    ]
    assert pouch.extra["pallet_quantity_unit"] == "pack"
    assert pouch.normalized_attributes["pallet_quantity"] == 144


# ---------------------------------------------------------------- tiers below the pack size
def test_tiers_below_the_pack_size_are_dropped_with_a_warning(adapter):
    variant = by_ref(adapter.parse_products(product("product_enveloppe_kraft_tiers_below_pack.html")))["EXK23354"]
    assert variant.extra["order_step"] == 250
    assert tiers(variant) == [(250, 500, Decimal("0.27")), (500, None, Decimal("0.25"))]
    assert any("2 tier(s) below the minimum order quantity 250" in w for w in variant.prices.warnings)
    assert variant.prices.metadata["site_tiers"] == [
        {"mi": 0, "ma": 99, "mo": "0.30"},
        {"mi": 100, "ma": 199, "mo": "0.29"},
        {"mi": 200, "ma": 499, "mo": "0.27"},
        {"mi": 500, "ma": 999999, "mo": "0.25"},
    ]
    assert variant.prices.metadata["site_tiers"][0]["mo"] == "0.30"  # raw price string kept
    assert variant.extra["pieces_per_site_unit"] == 1


# ---------------------------------------------------------------- other single variants
def test_single_variant_page(adapter):
    variant = only(adapter, "product_couverture_single_variant.html")
    assert variant.catalog_reference == "PCC150200"
    assert tiers(variant) == [
        (2, 5, Decimal("6.15")),
        (5, 21, Decimal("5.88")),
        (21, 101, Decimal("5.47")),
        (101, None, Decimal("4.90")),
    ]
    assert variant.extra["order_step"] == 2


def test_colour_and_tiers_of_a_pack_of_12(adapter):
    marker = by_ref(adapter.parse_products(product("product_marqueur_pack_of_12.html")))["DMPNXS15"]
    assert tiers(marker) == [
        (12, 13, Decimal("1.66")),
        (13, 49, Decimal("1.62")),
        (49, 97, Decimal("1.56")),
        (97, None, Decimal("1.49")),
    ]
    assert marker.normalized_attributes["color"] == "noir"


def test_info_column_first_and_outer_dimensions(adapter):
    pallet_box = by_ref(adapter.parse_products(product("product_palettisable_info_first.html")))["CPGA16"]
    assert pallet_box.description == "A16"
    assert pallet_box.title == ("Boite en carton palettisable type Galia 30 x 20 x 12,5 cm simple cannelure B A16")
    assert pallet_box.normalized_attributes["length_mm"] == 300
    assert pallet_box.normalized_attributes["width_mm"] == 200
    assert pallet_box.normalized_attributes["height_mm"] == 125
    assert pallet_box.normalized_attributes["pallet_quantity"] == 1800
    assert tiers(pallet_box) == [
        (25, 100, Decimal("0.56")),
        (100, 200, Decimal("0.53")),
        (200, 500, Decimal("0.49")),
        (500, None, Decimal("0.44")),
    ]


def test_accented_slug_page(adapter):
    variant = only(adapter, "product_alveole_accent_slug.html")
    assert variant.url == f"{WEB}/papier-alv%C3%A9ole-en-boite-distributrice/pr"
    assert variant.catalog_reference == "PPA3950"
    assert variant.normalized_attributes["pallet_quantity"] == 99


# ---------------------------------------------------------------- contract
def test_parse_product_refuses_a_multi_variant_page(adapter):
    with pytest.raises(PageParseError):
        adapter.parse_product(product("product_rabats_simple_cannelure.html"))


def test_parse_product_returns_the_single_variant(adapter):
    assert adapter.parse_product(product("product_couverture_single_variant.html")).catalog_reference == "PCC150200"


def test_parse_price_pages_matches_parse_products(adapter):
    page_ = product("product_rabats_simple_cannelure.html")
    products = adapter.parse_products(page_)
    prices = adapter.parse_price_pages(page_)
    assert [p.catalog_reference for p in prices] == [p.catalog_reference for p in products]
    assert [tiers(p) for p in prices] == [tiers(p) for p in products]


def test_product_page_without_formats_table_is_rejected(adapter):
    text = fixture_text("carton/product_couverture_single_variant.html")
    stripped = re.sub(r"<table[^>]*product-formats.*?</table>", "", text, flags=re.DOTALL)
    assert not parse_html(stripped).cssselect("table.product-formats")
    with pytest.raises(UnexpectedPageError):
        adapter.parse_products(make_page(stripped, PRODUCT_URLS["product_couverture_single_variant.html"]))


def test_variants_table_without_rows_is_a_parse_error(adapter):
    doc = parse_html(fixture_text("carton/product_couverture_single_variant.html"))
    for body in doc.cssselect("table.product-formats tbody"):
        body.getparent().remove(body)
    html = tostring(doc, encoding="unicode")
    with pytest.raises(PageParseError):
        adapter.parse_products(make_page(html, PRODUCT_URLS["product_couverture_single_variant.html"]))


# ---------------------------------------------------------------- one unusable row
def _pouches_with_unusable_row(rows: int = 1) -> str:
    """The pochettes page where the first ``rows`` data-tarifs are empty: those variants have no price tier."""
    return re.sub(
        r'data-tarifs="[^"]*"',
        'data-tarifs="[]"',
        fixture_text("carton/product_pochettes_price_per_box.html"),
        count=rows,
    )


def test_one_unusable_variant_row_is_skipped_and_flagged_without_failing_its_siblings(adapter):
    url = PRODUCT_URLS["product_pochettes_price_per_box.html"]
    healthy = by_ref(adapter.parse_products(product("product_pochettes_price_per_box.html")))

    products = adapter.parse_products(make_page(_pouches_with_unusable_row(), url))

    assert [p.catalog_reference for p in products] == ["LPS2216T", "LPS1612D", "LPS2216D"]
    assert all(tiers(p) == tiers(healthy[p.catalog_reference]) for p in products)
    assert all(any("LPS1612T" in w and "no usable price tier" in w for w in p.warnings) for p in products)
    assert not any("variant skipped" in w for w in healthy["LPS1612T"].warnings)
    # the price refresh isolates the row the same way
    pages = adapter.parse_price_pages(make_page(_pouches_with_unusable_row(), url))
    assert [p.catalog_reference for p in pages] == ["LPS2216T", "LPS1612D", "LPS2216D"]


def test_a_family_page_without_any_usable_variant_row_is_still_an_error(adapter):
    url = PRODUCT_URLS["product_pochettes_price_per_box.html"]
    html = _pouches_with_unusable_row(rows=4)

    with pytest.raises(PageParseError, match="no usable price tier"):
        adapter.parse_products(make_page(html, url))
    with pytest.raises(PageParseError, match="no usable price tier"):
        adapter.parse_price_pages(make_page(html, url))

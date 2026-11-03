"""carton.fr end-to-end on the saved fixtures, through the real catalog sync and price refresh.

The plan is the only root. The fixtures serve the plan, a few family pages and some product pages; every other URL
answers 404, and a 404 on any page makes a run partial. The assertions check that the unserved pages are exactly the
failed ones and that everything else is stored as the adapter reads it: one product per variant row, the family URL
shared by its variants, navigation categories with their ancestors, per-piece price tiers.
"""

from __future__ import annotations

from decimal import Decimal
from types import SimpleNamespace

import pytest
from sqlalchemy import func, select

from competitor_catalog.core.adapter import load_adapter
from competitor_catalog.core.config import load_competitor_config
from competitor_catalog.db import repositories as repo
from competitor_catalog.db.models import Category, Product, ScrapeObservation, ScrapeRunItem
from competitor_catalog.db.session import transaction
from competitor_catalog.services.catalog_sync import CatalogSync, CatalogSyncOptions
from competitor_catalog.services.price_refresh import PriceRefresh, PriceRefreshOptions
from competitor_catalog.settings import DEFAULT_COMPETITOR_CONFIG_DIR
from tests.conftest import FakeFetcher, fixture_text, make_page

pytestmark = pytest.mark.db

BASE = "https://www.carton.fr"
PLAN = f"{BASE}/plan-du-site"

# fixture file -> the URL the plan links to (the URL the engine requests)
FAMILIES = {
    "family_top_cartons.html": f"{BASE}/cartons/f",  # top family, 25 cards
    "family_sub_cutter.html": f"{BASE}/cutter/f",  # sub family under Accessoires (its parent is not served)
    "family_sub_palettisable.html": f"{BASE}/boite-en-carton-palettisable/f",  # sub family of Cartons, 1 card
    "family_empty_semi_automatique.html": f"{BASE}/boite-en-carton-a-rabats-avec-fond-semi-automatique-sans-adhesif/f",
    "family_empty_etiquettes_autocollantes.html": f"{BASE}/etiquettes-autocollantes/f",
}
PRODUCTS = {
    "product_rabats_simple_cannelure.html": f"{BASE}/boite-en-carton-a-rabats-simple-cannelure/pr",  # 17 variants
    "product_palettisable_info_first.html": f"{BASE}/boite-en-carton-palettisable/pr",  # 8, outer dimensions
    "product_bouteilles_partial_unavailable.html": f"{BASE}/boite-d-expedition-pour-bouteilles/pr",  # 6, 2 unavailable
    "product_sachet_zip_price_per_pack.html": f"{BASE}/sachet-plastique-transparent-a-fermeture-zip/pr",  # 10, per pack
    "product_pochettes_price_per_box.html": f"{BASE}/pochettes-porte-documents-adhesive-transparente/pr",  # 4, per box
    "product_papier_de_soie_unavailable.html": f"{BASE}/papier-de-soie/pr",  # 1 variant, unavailable, tiers below MOQ
    "product_cutter_with_crosssell.html": f"{BASE}/cutter-a-lame-retractable/pr",  # blade row dropped
    "product_cutter_securite_with_crosssell.html": f"{BASE}/cutter-de-securite-fiskars-pro/pr",  # blade row dropped
    "product_lames_plan_only.html": f"{BASE}/lames-pour-cutter-fiskars/pr",  # only linked from the plan
    "product_enveloppe_kraft_tiers_below_pack.html": (
        f"{BASE}/enveloppe-d-expedition-en-papier-kraft-avec-rabat-adhesif/pr"  # tiers below the pack size
    ),
    "product_format_long_row_without_data.html": (
        f"{BASE}/boite-en-carton-format-long-a-grande-ouverture-double-cannelure/pr"  # one row without data-tarifs
    ),
    "product_gaine_two_tables.html": f"{BASE}/gaine-filet-de-protection-en-mousse/pr",  # two tables on one page
}
RABATS = PRODUCTS["product_rabats_simple_cannelure.html"]
LAMES = PRODUCTS["product_lames_plan_only.html"]
CUTTER_A_LAME = PRODUCTS["product_cutter_with_crosssell.html"]
PALETTISABLE = FAMILIES["family_sub_palettisable.html"]
CUTTER = FAMILIES["family_sub_cutter.html"]
CARTONS = FAMILIES["family_top_cartons.html"]
SEMI_AUTO = FAMILIES["family_empty_semi_automatique.html"]
ETIQUETTES = FAMILIES["family_empty_etiquettes_autocollantes.html"]
VARIANT_COUNT = 59  # rows of the 12 product pages above (cross-sell rows excluded)


def _site() -> dict[str, str]:
    """URL -> saved page, for the plan, the served families and the served products."""
    site = {PLAN: fixture_text("carton/plan.html")}
    for name, url in {**FAMILIES, **PRODUCTS}.items():
        site[url] = fixture_text(f"carton/{name}")
    return site


def _unserved(adapter) -> set[str]:
    """Every URL that the plan or a served family links to, minus the pages the fixtures serve."""
    wanted: set[str] = set()
    plan = adapter.parse_listing(make_page(fixture_text("carton/plan.html"), PLAN))
    wanted |= set(plan.child_category_urls) | {link.url for link in plan.product_links}
    for name, url in FAMILIES.items():
        listing = adapter.parse_listing(make_page(fixture_text(f"carton/{name}"), url))
        wanted |= {link.url for link in listing.product_links}
    return wanted - set(_site())


@pytest.fixture
def carton(factory):
    config = load_competitor_config(DEFAULT_COMPETITOR_CONFIG_DIR, "carton_fr")
    with transaction(factory) as s:
        competitor_id = repo.upsert_competitor(s, config).id
    return SimpleNamespace(factory=factory, adapter=load_adapter(config), competitor_id=competitor_id)


def _sync(env, site, **options):
    fetcher = FakeFetcher(site)
    result = CatalogSync(env.adapter, fetcher, env.factory, env.competitor_id).run(CatalogSyncOptions(**options))
    return result, fetcher


def _refresh(env, site, **options):
    fetcher = FakeFetcher(site)
    result = PriceRefresh(env.adapter, fetcher, env.factory, env.competitor_id).run(PriceRefreshOptions(**options))
    return result, fetcher


def _items(env, run_id: int) -> list[tuple[str, str, str]]:
    """(item_type, url, status) of one run."""
    with transaction(env.factory) as s:
        rows = s.scalars(select(ScrapeRunItem).where(ScrapeRunItem.scrape_run_id == run_id))
        return [(i.item_type, i.url, i.status) for i in rows]


def _rows(env) -> dict[str, dict]:
    """Stored products by catalog reference (plain values, read inside the session)."""
    with transaction(env.factory) as s:
        return {
            p.catalog_reference: {
                "id": p.id,
                "identity_key": p.identity_key,
                "url": p.url,
                "category_url": p.category.url if p.category else None,
                "availability": p.extra.get("availability"),
            }
            for p in s.scalars(select(Product).where(Product.competitor_id == env.competitor_id))
        }


def _count(env, model) -> int:
    """Rows of a model that belong to the competitor (products, categories)."""
    with transaction(env.factory) as s:
        return s.scalar(select(func.count()).select_from(model).where(model.competitor_id == env.competitor_id))


def _observation_count(env) -> int:
    with transaction(env.factory) as s:
        return s.scalar(select(func.count()).select_from(ScrapeObservation))


def _expected_variants(adapter) -> dict[str, str]:
    """reference -> family URL, as the adapter reads the served product pages."""
    expected: dict[str, str] = {}
    for name, url in PRODUCTS.items():
        for data in adapter.parse_products(make_page(fixture_text(f"carton/{name}"), url)):
            expected[data.catalog_reference] = url
    return expected


# --------------------------------------------------------------------------- catalog sync


def test_plan_sync_stores_one_product_per_variant_and_fails_only_unserved_pages(carton):
    site = _site()
    result, fetcher = _sync(carton, site)

    unserved = _unserved(carton.adapter)
    assert result.status == "partial"
    assert {url for _, url, status in _items(carton, result.run_id) if status == "not_found"} == unserved
    assert {status for _, _, status in _items(carton, result.run_id)} <= {"succeeded", "not_found"}
    # every served page is requested exactly once, nothing else is requested besides the unserved pages
    assert len(fetcher.requests) == len(set(fetcher.requests))
    assert set(fetcher.requests) == set(site) | unserved

    expected = _expected_variants(carton.adapter)
    assert len(expected) == VARIANT_COUNT
    rows = _rows(carton)
    assert set(rows) == set(expected)
    with transaction(carton.factory) as s:
        assert s.scalar(select(func.count()).select_from(Product)) == VARIANT_COUNT  # no duplicate row
    for ref, url in expected.items():
        assert rows[ref]["identity_key"] == f"ref:{ref}"
        assert rows[ref]["url"] == url  # the family URL, shared by the variants of one page

    assert sum(1 for url in expected.values() if url == RABATS) == 17
    assert len({rows[ref]["id"] for ref, url in expected.items() if url == RABATS}) == 17
    # the plan-only blade product: stored once, under its own page, in the cutter family
    assert rows["DUL1810"]["url"] == LAMES and rows["DUL1910"]["url"] == LAMES
    assert rows["DUL1810"]["category_url"] == CUTTER
    # the cross-sell blades listed on the cutter pages are not stored there
    assert rows["DUR18"]["url"] == CUTTER_A_LAME
    # availability: the row class "unavailable", not the JSON-LD (always InStock)
    assert {ref for ref, row in rows.items() if row["availability"] == "unavailable"} == {
        "CHX756B",
        "CHX7512B",
        "PPS50751",
        "CLH1303030",
    }


def test_families_become_categories_linked_to_their_navigation_ancestors(carton):
    _sync(carton, _site())
    with transaction(carton.factory) as s:
        cats = {c.url: c for c in s.scalars(select(Category).where(Category.competitor_id == carton.competitor_id))}
        # only the served family pages create categories: the home (Accueil) and the unserved families do not
        assert set(cats) == set(FAMILIES.values())

        cartons = cats[CARTONS]
        assert (cartons.kind, cartons.depth, cartons.parent_id) == ("top_family", 1, None)
        assert cartons.breadcrumb == [{"name": "Accueil", "url": f"{BASE}/"}]

        palettisable = cats[PALETTISABLE]
        assert (palettisable.kind, palettisable.depth, palettisable.parent_id) == ("sub_family", 2, cartons.id)
        assert [a["name"] for a in palettisable.breadcrumb] == ["Accueil", "Cartons"]

        assert cats[SEMI_AUTO].parent_id == cartons.id
        assert cats[SEMI_AUTO].kind == "sub_family" and cats[SEMI_AUTO].depth == 2

        # Accessoires (the parent of Cutters) and Etiquettes are not served: no row to link to, the parent is
        # remembered in details until that page is crawled
        assert cats[CUTTER].kind == "sub_family" and cats[CUTTER].parent_id is None
        assert cats[CUTTER].details["parent_url"] == f"{BASE}/accessoires/f"
        assert cats[ETIQUETTES].parent_id is None
        assert cats[ETIQUETTES].details["parent_url"] == f"{BASE}/etiquettes/f"

    rows = _rows(carton)
    assert rows["CPGA16"]["category_url"] == PALETTISABLE  # a product points at its own family row
    assert rows["DUS19"]["category_url"] == CUTTER


def test_variant_prices_are_stored_per_piece_with_their_tiers(carton):
    _sync(carton, _site())
    with transaction(carton.factory) as s:
        pids = dict(s.execute(select(Product.catalog_reference, Product.id)).all())

        def tiers(ref: str) -> list[tuple]:
            return [(o["min_quantity"], o["max_quantity"], o["price"]) for o in repo.latest_observations(s, pids[ref])]

        # plain row: tiers from data-tarifs, the first one starts at the minimum order quantity
        assert tiers("CBS161211") == [
            (25, 100, Decimal("0.31")),
            (100, 200, Decimal("0.28")),
            (200, 500, Decimal("0.24")),
            (500, None, Decimal("0.19")),
        ]
        # per pack (sold by pack of 100): the price of one pack divided by its 100 pieces
        assert tiers("SPS465") == [
            (100, 200, Decimal("0.066")),
            (200, 500, Decimal("0.0612")),
            (500, 1000, Decimal("0.0539")),
            (1000, None, Decimal("0.044")),
        ]
        assert tiers("LPS1612T") == [
            (1000, 2000, Decimal("0.03681")),
            (2000, 5000, Decimal("0.03519")),
            (5000, 10000, Decimal("0.03276")),
            (10000, None, Decimal("0.02945")),
        ]
        # tiers entirely below the pack size are dropped; the first kept tier starts at the pack size
        assert tiers("EXK23354") == [(250, 500, Decimal("0.27")), (500, None, Decimal("0.25"))]
        assert repo.price_for_quantity(s, pids["EXK23354"], Decimal(250))[0]["price"] == Decimal("0.27")
        # only one tier, unavailable product
        assert tiers("PPS50751") == [(480, None, Decimal("0.04"))]
        # the row without data-tarifs: tiers rebuilt from the visible prices
        assert tiers("CLH1303030") == [
            (10, 100, Decimal("11.50")),
            (100, 200, Decimal("10.81")),
            (200, 500, Decimal("9.89")),
            (500, None, Decimal("8.97")),
        ]
        # a plan-only product (cross-sell blade), and a row of the second table
        assert tiers("DUL1810") == [
            (1, 2, Decimal("3.07")),
            (2, 5, Decimal("2.94")),
            (5, 10, Decimal("2.74")),
            (10, None, Decimal("2.47")),
        ]
        assert tiers("PGM75500") == [
            (2, 100, Decimal("24.86")),
            (100, 200, Decimal("24.30")),
            (200, 500, Decimal("23.46")),
            (500, None, Decimal("22.31")),
        ]

        observations = list(s.scalars(select(ScrapeObservation)))
        assert {
            (o.price_basis, o.currency, o.tax_mode, o.price_unit, o.quantity_unit, o.price_unit_quantity)
            for o in observations
        } == {("unit", "EUR", "excl_tax", "unité", "unité", Decimal(1))}

        history = repo.price_history(s, pids["EXK23354"])
        assert len(history[-1].metadata_["site_tiers"]) == 4  # the dropped tiers are kept as published
        assert history[-1].metadata_["availability"] == "in_stock"

        product = s.get(Product, pids["CBS161211"])
        assert product.normalized_attributes["inner_length_mm"] == 160
        assert product.normalized_attributes["bundle_quantity"] == 25
        assert product.title == "Boite en carton à rabats simple cannelure 16 x 12 x 11 cm simple cannelure B"


def test_a_second_sync_updates_the_same_rows(carton):
    site = _site()
    first, _ = _sync(carton, site)
    before = _rows(carton)
    categories_before = _count(carton, Category)
    observations_before = _observation_count(carton)

    second, _ = _sync(carton, site)

    assert second.status == first.status == "partial"
    assert second.counters["products_created"] == 0
    assert second.counters["products_updated"] == VARIANT_COUNT
    after = _rows(carton)
    assert {ref: row["id"] for ref, row in after.items()} == {ref: row["id"] for ref, row in before.items()}
    assert _count(carton, Category) == categories_before
    assert _observation_count(carton) == 2 * observations_before  # one new capture per tier, not a new product
    with transaction(carton.factory) as s:
        captures = s.scalar(
            select(func.count(func.distinct(ScrapeObservation.capture_id))).where(
                ScrapeObservation.product_id == before["CBS161211"]["id"]
            )
        )
        assert captures == 2


# --------------------------------------------------------------------------- price refresh


def test_price_refresh_fetches_each_shared_page_once(carton):
    site = _site()
    _sync(carton, site)
    refs = [ref for ref, url in _expected_variants(carton.adapter).items() if url == RABATS] + ["DUL1810", "DUL1910"]

    refresh, fetcher = _refresh(carton, site, references=refs)

    assert refresh.status == "succeeded"
    assert fetcher.requests.count(RABATS) == 1  # 17 variants, one request
    assert fetcher.requests.count(LAMES) == 1  # 2 variants of one page, one request
    assert len(fetcher.requests) == 2
    assert refresh.counters["products_seen"] == 19 and refresh.counters["pages_fetched"] == 2
    rows = _rows(carton)
    with transaction(carton.factory) as s:
        for ref in refs:  # one capture per sync and per refresh, for every refreshed variant
            captures = s.scalar(
                select(func.count(func.distinct(ScrapeObservation.capture_id))).where(
                    ScrapeObservation.product_id == rows[ref]["id"]
                )
            )
            assert captures == 2, ref


# --------------------------------------------------------------------------- resume after a crash
#
# The 8-variant page is reached through its family page (a listing link, not a root): the resume path
# only skips a product that a listing links to, the product pages given as roots are always fetched again.

PALETTISABLE_PRODUCT = PRODUCTS["product_palettisable_info_first.html"]
PALETTISABLE_REFS = ["CPGA16", "CPGA15", "CPGA14", "CPGA13", "CPGA12", "CPGA11", "CPGA10", "CPGA09"]


class SimulatedCrash(BaseException):
    """A process killed between two variant transactions. Not an Exception: nothing in the engine catches it."""


def _crash_before_variant(monkeypatch, reference: str) -> None:
    original = CatalogSync._store_product

    def store(self, tracker, link, data, page, **kwargs):
        if data.catalog_reference == reference:
            raise SimulatedCrash(reference)
        return original(self, tracker, link, data, page, **kwargs)

    monkeypatch.setattr(CatalogSync, "_store_product", store)


def _interrupted_sync(carton, monkeypatch) -> dict[str, str]:
    """A sync of the palettisable family whose 8-variant page dies before its 3rd variant."""
    site = {
        PALETTISABLE: fixture_text("carton/family_sub_palettisable.html"),
        PALETTISABLE_PRODUCT: fixture_text("carton/product_palettisable_info_first.html"),
    }
    _crash_before_variant(monkeypatch, "CPGA14")
    with pytest.raises(SimulatedCrash):
        CatalogSync(carton.adapter, FakeFetcher(site), carton.factory, carton.competitor_id).run(
            CatalogSyncOptions(root_urls=[PALETTISABLE])
        )
    monkeypatch.undo()
    assert set(_rows(carton)) == {"CPGA16", "CPGA15"}  # the first two variants were committed
    return site


def test_resume_after_a_crash_between_two_variants_stores_the_unsaved_ones(carton, monkeypatch):
    site = _interrupted_sync(carton, monkeypatch)

    resumed, fetcher = _sync(carton, site, root_urls=[PALETTISABLE], resume_within_hours=48)

    assert resumed.status == "succeeded"
    assert fetcher.requests.count(PALETTISABLE_PRODUCT) == 1  # the partly stored page is fetched again
    assert set(_rows(carton)) == set(PALETTISABLE_REFS)


def test_a_plain_sync_after_the_crash_stores_the_unsaved_variants(carton, monkeypatch):
    site = _interrupted_sync(carton, monkeypatch)

    result, _ = _sync(carton, site, root_urls=[PALETTISABLE])

    assert result.status == "succeeded"
    assert set(_rows(carton)) == set(PALETTISABLE_REFS)
    assert result.counters["products_created"] == 6 and result.counters["products_updated"] == 2


# --------------------------------------------------------------------------- roots, resume of root pages
def _warnings(env, run_id: int) -> list[str]:
    with transaction(env.factory) as s:
        rows = s.scalars(select(ScrapeRunItem).where(ScrapeRunItem.scrape_run_id == run_id)).all()
        return [w for item in rows for w in (item.warnings or [])]


def test_an_unreadable_secondary_root_makes_the_run_partial_without_losing_the_other_roots(carton):
    missing = f"{BASE}/xxx-inexistant/pr"

    result, _ = _sync(carton, _site(), root_urls=[LAMES, missing, CUTTER_A_LAME])

    assert result.status == "partial"
    assert ("listing_page", missing, "not_found") in _items(carton, result.run_id)
    assert {"DUL1810", "DUL1910", "DUR18"} <= set(_rows(carton))


def test_a_run_whose_every_root_is_unreadable_fails(carton):
    result, _ = _sync(carton, _site(), root_urls=[f"{BASE}/xxx-inexistant/pr", f"{BASE}/yyy-inexistant/pr"])

    assert result.status == "failed"
    assert _count(carton, Product) == 0


def test_resume_skips_a_root_product_page_whose_variants_are_all_recent(carton):
    first, _ = _sync(carton, _site(), root_urls=[LAMES])
    assert first.status == "succeeded" and _count(carton, Product) == 2
    observations = _observation_count(carton)

    second, fetcher = _sync(carton, _site(), root_urls=[LAMES], resume_within_hours=48)

    assert second.status == "succeeded"
    assert second.counters["products_seen"] == 2 and second.counters["products_created"] == 0
    assert _observation_count(carton) == observations  # not captured again
    assert ("product", LAMES, "skipped") in _items(carton, second.run_id)


def test_the_missing_category_warning_is_given_once_per_page(carton):
    result, _ = _sync(carton, _site(), root_urls=[LAMES])  # the family category was not crawled

    assert result.counters["products_seen"] == 2
    assert sum("not found in database" in w for w in _warnings(carton, result.run_id)) == 1


def test_page_variants_is_only_stored_for_a_multi_variant_page(carton):
    _sync(carton, _site(), root_urls=[LAMES, PRODUCTS["product_papier_de_soie_unavailable.html"]])

    with transaction(carton.factory) as s:
        extra = {p.catalog_reference: p.extra for p in s.scalars(select(Product))}
    assert extra["DUL1810"]["page_variants"] == 2
    single = next(e for ref, e in extra.items() if not ref.startswith("DU"))
    assert "page_variants" not in single

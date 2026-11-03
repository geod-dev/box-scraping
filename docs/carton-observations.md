# carton.fr: observations (2026-11-03)

Source of truth: the public HTML of `www.carton.fr`, read through Scrape.do plain requests:
the plan of the site (`/plan-du-site`), the family pages (`/<slug>/f`) and the product pages
(`/<slug>/pr`). Each product page holds a variants table, so one page gives several products.
The raw recon captures stay outside the repo; the saved pages used by the tests are in
`tests/fixtures/carton/` (see its README). The adapter is
`src/competitor_catalog/adapters/carton/` and the configuration is
`config/competitors/carton_fr.yaml`.

Legend: **[confirmed]** seen in the saved pages; **[assumption]** inferred, not proven;
**[open]** not decidable from the data we have.

## 1. Why the plan page, the family pages and the product pages

* **[confirmed]** `/plan-du-site` is the only complete source: one page gives the whole tree
  (8 top families, 32 sub-families) and the 74 product pages. The sitemap has the same 74
  products but only 38 family pages (the 2 empty families are missing from it).
* **[confirmed]** Only a page the engine fetches can create a category. The 40 family pages are
  therefore fetched too (1 request each): they give the category row (name, parent from the
  breadcrumb) and the expected item count.
* **[confirmed]** A product page is the sellable unit for several products: one family page
  (`/<slug>/pr`) shows a table with one row per variant (reference, dimensions, colour, quality,
  pack size, prices, availability). The engine stores one product per variant row.

## 2. Access and cost

* **[confirmed]** Plain Scrape.do request (`render: false`, `super: false`, `geo_code: fr`),
  **1 credit** per page, HTTP 200 on every catalog page. `geoCode` is irrelevant: `marqueur-permanent`
  fetched with and without `geoCode` gave byte-identical pages with the same price data.
* **[confirmed]** No WAF, captcha or block page seen in about 130 plain requests. No
  `block_page_markers` are configured.
* **[confirmed]** `robots.txt` has **no `Crawl-delay`**. It disallows `/home/motPasseOublie`,
  `/home/identification`, `/Commande/Paiement/` and `/Compte/Commande/`; none of the crawled
  URLs is under them.
* **[confirmed]** **502 ROTATION_FAILED** (`ErrorCode 90`): a URL that does not exist answers
  a Scrape.do 502 that is **not charged** (cost 0). The same 502 can be a transient rotation
  failure, so it is not mapped to "gone": it stays a transient error (`max_attempts: 3`), the
  item is `failed`, and the run is `partial`. Nothing is marked missing. Removal is detected only
  by absence from the plan on a complete full run. Each such attempt takes about 60 s, so with
  `max_attempts: 3` a missing page costs about 3 min of wall time, which is not counted in the
  ~5 min full-sync estimate below.
* **[confirmed]** Pacing: `request_interval_seconds: 2.0`, `request_jitter_seconds: 0.5`
  (1.5 to 2.5 s between starts).
* **Cost** (**[confirmed]** page count, **[assumption]** duration from the pacing):
  * full catalog sync: **115 requests** (1 plan + 40 family pages + 74 product pages), about 5 min;
  * price refresh: **74 requests** (one per product page, not one per variant), about 3 min;
  * recon (plan, all family pages needed, 74 product pages and the JS script): about 130 credits.
* `--skip-products` crawls only the plan and the family pages: the run reports
  `product_links_discovered` and no skipped items. A product URL given as `--root-url` is still
  fetched (one request): a root is read before it can be classified, and only then is it known to be
  a product page, which `--skip-products` then drops.
* `estimate_hints`: `listing_pages: 41`, `products: 74`.

## 3. Platform and URL types

* **[confirmed]** ASP.NET MVC site, server-rendered, UTF-8 pages that mix raw characters and
  numeric entities (`&#xE0;`). The adapter parses the decoded text with lxml, never with a regex
  on the raw bytes.
* **[confirmed]** Three kinds of URL are in scope:
  * `/plan-du-site`: the plan;
  * `/<slug>/f`: a family page (category). A top family is `/cartons/f`; a sub-family is
    `/cutter/f`. `/f` and `/pr` may share a slug (`boite-en-carton-palettisable`);
  * `/<slug>/pr`: a product family page (the variants table).
* **[confirmed]** Out of scope: `/c`, `/act`, `/agences/...`, the home page, promotions. The adapter
  raises `UnexpectedPageError` on them: an unknown page must never look like an empty category.
* **[confirmed]** One slug has an accent: `papier-alvéole-en-boite-distributrice`. The HTML href
  has the entity, the sitemap has a raw `é`, and the percent-encoded form works. URLs are
  normalised the same way everywhere: host lower-case, `https`, path percent-decoded,
  lower-cased, re-encoded (`/PAPIER-ALV%c3%a9OLE-.../PR/` gives the same URL as the plan's
  href), no trailing slash, no query and no fragment. The stored URL of that slug is
  `https://www.carton.fr/papier-alv%C3%A9ole-en-boite-distributrice/pr`.
* **[confirmed]** `/Cartons/f/?utm_source=x#a` and `/cartons/f` are the same category.

## 4. The plan as catalog source

* **[confirmed]** 8 top families: cartons, enveloppes, sachets, protection, adhesifs, etiquettes,
  palettisation, accessoires (in this order). 32 sub-families below them. 74 unique product links.
* **[confirmed]** Products per top family in the plan: cartons 25, enveloppes 7, sachets 3,
  protection 13, adhesifs 13, etiquettes 1, palettisation 4, accessoires 8 (sum 74).
* **[confirmed]** Two sub-families are **empty** (no product, the lead says "Aucun produit ne
  correspond exactement à votre recherche"): `etiquettes-autocollantes` (under `etiquettes`) and
  `boite-en-carton-a-rabats-avec-fond-semi-automatique-sans-adhesif` (under `cartons`). Both are
  in the plan but not in the sitemap. They are stored as categories with 0 products.
* **[confirmed]** The union of the products listed on the 40 family pages is 73 of the 74 plan
  products. `lames-pour-cutter-fiskars` is only in the plan and the sitemap: no family lists it.
  Its category comes from its own breadcrumb (`Accessoires > Cutters`).
* **[confirmed]** The family pages do not link their sub-families, so the plan is the only place
  where the sub-family tree is read. A sub-family's parent comes from its own breadcrumb.

## 5. Family pages (`/f`)

* **[confirmed]** Title `h1.page-header__title`; lead `.page-header__lead` ("25 références en
  stock, livrées en 24h", "1 référence en stock...", "Aucun produit ne correspond exactement à
  votre recherche."); breadcrumb `nav.site-breadcrumb`; cards `article.product-card` with one
  link per card to its `/pr` page (the same href is repeated in the card: deduplicated).
* **[confirmed]** No pagination, no JSON-LD, no canonical link, no infinite scroll. A top family
  lists the union of the products of its sub-families (so a `--category <top>` sync reaches all
  of them through the cards).
* **[confirmed]** The lead gives the expected count: `expected_item_count` (cartons 25, protection
  13, cutter 2, palettisable 1, the two empty families 0). A lead that cannot be read is an
  `UnexpectedPageError`, never an empty family. A count lower than the cards would flag the run
  as incomplete (truncated page).
* **[confirmed]** The third plan product of "Cutters" is not on the Cutters page: normal, the
  page lists 2 products, and the 3rd is `lames-pour-cutter-fiskars` (see section 4).

## 6. Product pages and the variants table

* **[confirmed]** One product page = one family page = 1 to 17 variant rows (the largest is
  `boite-en-carton-a-rabats-simple-cannelure`, 17 rows, 174 KB). 74 pages, **290 rows**, of which
  **2 are cross-sell rows** (below): **288 variants**, **36 unavailable**, no duplicate reference.
* **[confirmed]** Structure: `table.product-formats`; the preheader (`tr.product-formats-preheader`)
  gives the group titles (`Dimensions intérieures`, `Dimensions extérieures`, `du rouleau`, `du
  film`, `de la feuille`, `du papier`, `de la coiffe`...) and the price title (`Prix unitaire (€
  HT)`, or `Prix du pack (€ HT)` / `Prix de la boite (€ HT)` on 3 pages); the header row gives
  the column names; each body row (`tr.product-formats-row`, class `unavailable` when out of
  stock) gives the cells.
* **[confirmed]** The k-th `th` of the header row is the name of the k-th `td` of the row. Column
  sets vary (28 header sets). `Info` may come before `Dimensions`. The sold-by cell always has
  `data-label="Paquet de"`, whatever its header (`Vendu par`, `Vendu par pack de`, `boite de`,
  `rame de`). Cells are never indexed with `prdcol-N` offsets.
* **[confirmed]** Two pages have **two tables**, on the same page with different tier sets:
  the gaine filet de protection (`PGM7530` and `PGM75500`; the second table's first cell is
  `prdcol-1`, so an index-based parse returns an empty reference) and the film étirable mini-bobine
  (`LFM1015023T` with 10-piece steps, `LFM1215023T` with a step of 36). Every table is read.
* **[confirmed]** Row attributes: `data-idm` (uuid), `data-nbparconditionnement` (order step,
  `nbc`), `data-nbparpalette` (`nbp`), and `data-tarifs`, a JSON list of 4 breakpoints
  `{"mi","ma","mo"}` (quantity bounds in the quantity unit; `mo` is the HT price per unit; the last
  `ma` is 999999).
* **[confirmed]** **Cross-sell rows**: `product_cutter_with_crosssell` and
  `product_cutter_securite_with_crosssell` also list the blade rows `DUL1810` and `DUL1910`, which
  belong to `lames-pour-cutter-fiskars` (same `data-idm`). The adapter keeps a row only when its
  reference starts with the family SKU (JSON-LD `sku`); the 2 rows are dropped with a warning
  (`cross-sell rows ignored: DUL1810`). On the lames page they are real products.
* **[confirmed]** One row of the whole site (`CLH1303030`, unavailable, on the
  `boite-en-carton-format-long-a-grande-ouverture-double-cannelure` page) has **no `data-*`
  attributes**. Its tiers are rebuilt from the visible prices and the tier headers (section 7).
* **[confirmed]** Single-variant pages exist (`couverture-de-protection`, `boite-en-carton-75-verres`).
  The adapter's `parse_product` returns the variant there.
* **[confirmed]** The JSON-LD `Product` is not reliable: `availability` is `InStock` on all 74
  pages, even when every variant is unavailable (papier-kraft-en-rouleau: 6 of 6 rows
  unavailable), and its `price` is not used. The `unavailable` row class is the only source of
  availability. `brand` is always `carton.fr`, including for Fiskars or Pentel products (the real
  brand is only in the names), so `brand` is stored as `None` and the site value is kept in
  `extra.site_brand`.
* **[confirmed]** No EAN, GTIN or MPN anywhere on the site. No sale price, no struck price, no
  "sur devis" or quote-only product (0 hits on the 74 pages).

## 7. Prices: unit, pack and tier rules

* **[confirmed]** Every price is **HT** (excluding VAT), in EUR. The TTC shown on the site is
  computed by the script (HT x 1.2) and is not stored. `tax_mode = excl_tax`, like Antalis
  and Cenpac. A TTC comparison needs 20 % VAT.
* **[confirmed]** The site's own script (`js_produit.js`, saved and read) is the only evidence of
  the pricing rule, since no cart was used (adding to the cart was never called). The script:
  * the customer's quantity moves in multiples of the order step `nbc`
    (`data-nbparconditionnement`);
  * the unit price is the **first breakpoint whose `ma` is >= the quantity**.

* **Unit of the stored price** (decision): one **piece** (`price_basis = unit`,
  `price_unit_quantity = 1`, `quantity_unit = price_unit = "unité"`). The first tier starts at the
  minimum orderable quantity, so that its price is the one `price_position` compares.
* **Per-pack tables** (**[confirmed]** on 3 pages, 19 variants: the sachet zip with white strips,
  the sachet zip, the pochettes porte-documents): the price header is `Prix du pack` or `Prix de la
  boite`, `Paquet de` is 100 or 1 000 and `nbc` is 1. The stored unit price is the pack price
  divided by the pieces per pack. Example: `SPS465`, tier from 100 pieces at 0.066 HT per piece
  (pack price 6.60 for 100). The raw pack price is kept in `metadata.site_tiers`.
* **Tiers below the order step** (**[confirmed]** 41 variants on 12 pages: the 6 enveloppe
  families, `film-etirable-manuel-preetire`, `gaine-filet-de-protection-en-mousse`,
  `papier-de-calage`, `papier-de-soie`, `papier-kraft-en-feuille`, `sachet-a-bulles`). A breakpoint
  with `ma < nbc` can never apply to an order (a customer orders multiples of `nbc`), so it is
  **dropped from the observations** with a warning (`N tier(s) below the minimum order quantity
  X ignored (site JS pricing rule)`). The raw breakpoints stay in `metadata.site_tiers`. Example:
  `EXK23354` (order step 250): the 0-99, 100-199 and 200-499 breakpoints are read as
  0.30, 0.29 and 0.27 HT per piece; the 0-99 and 100-199 ones are dropped, so the stored tiers are
  `[250, 500) 0.27` and `[500, ...) 0.25`. The open point on this rule is section 12.
* **Bounds**: the site's `mi` and `ma` are inclusive, so `max_quantity = (ma + 1) x pieces`
  (exclusive) and the last breakpoint (`ma = 999999`) is open-ended (`max_quantity` null). Prices
  stay `Decimal` (exact: `14.30 / 100 = 0.143`).
* **Row without `data-tarifs`** (`CLH1303030`, unavailable): the tiers are rebuilt from the four
  visible prices (`td.product-formats-row__cell--unit-price`, French decimal comma) and the four
  tier headers (`- de 100`, `100 et +`, `200 et +`, `500 et +`). Expected: `(10, 100, 11.50)`,
  `(100, 200, 10.81)`, `(200, 500, 9.89)`, `(500, open, 8.97)`, the same breaks as its siblings. A
  warning says so. The adapter refuses (`PageParseError`) when the number of prices and headers
  differ or the headers are not increasing.
* **Availability**: a `tr.unavailable` row keeps its prices and tiers and is stored with
  `metadata.availability = "unavailable"` and `extra.available = False`. The engine has no other
  availability concept.
* **[assumption]** The `unavailable` class is the site's stock flag. It has not been checked
  against a real order.

## 8. Identifiers, names and attributes

* **[confirmed]** Identity: `ref:<catalog_reference>` (the variant reference in upper case, for
  example `CBS161211`). The URL is **not unique**: all variants of a family page share the family
  URL (`https://www.carton.fr/boite-en-carton-a-rabats-simple-cannelure/pr`), which is allowed
  because only `(competitor_id, identity_key)` is unique. `external_id` = `data-idm` (None on
  `CLH1303030`).
* **[confirmed]** The family SKU (JSON-LD `sku`, 74 distinct values) is not always the prefix of
  the variant references: the cutters have the family SKU `DUR` / `DUS`, while the blade rows are
  `DUL1810` / `DUL1910`. The SKU is only used for the cross-sell guard.
* **[confirmed]** Category of a variant: its family page's breadcrumb, `Accueil > top > sub`
  (the product itself is not in the breadcrumb). `Accueil` is not stored as a category.
* **Title** (decision): the family `h1`, then the `Dimensions`, `Couleur`, `Qualité` and `Info`
  cells, each one only when non-empty and not already in the title. Footnote markers in `Info`
  (`BAL (1)`) are not added. Example, `CBS161211`: `Boite en carton à rabats simple cannelure 16 x
  12 x 11 cm simple cannelure B`. Why: a variant has no name of its own, and the matching engine
  reads the title and the category name.
* **Description**: the `Info` cell (`BAL (1)`, `A16`...), or None. The JSON-LD description is
  SEO text and is not used.
* **Images**: `img.product-thumbnail` (`/sm_` thumbnail); the zoom URL replaces `/sm_` by `/xl_`
  (for example `.../boite-en-carton-a-rabats-simple-cannelure/xl_01aa/ph_<uuid>`). The `ph_` uuid
  is the product's `idProduit`.
* **Attributes**: every property cell becomes an attribute. A column with a unit gets its group
  (`Dimensions intérieures | Longueur (cm)`). The sold-by cell is the synthetic `Paquet de`, and
  `Palette de` is kept unless it is 0.
* **Normalised attributes**: `options.attribute_mapping` accepts the bare label or the
  `"<group> | <header>"` form, so inner and outer dimensions do not collide. Verified:
  `CBS161211` gives `inner_length_mm 160`, `inner_width_mm 120`, `inner_height_mm 110`,
  `bundle_quantity 25`, `pallet_quantity 5200`. `CPGA16` (outer group) gives `length_mm 300`,
  `width_mm 200`, `height_mm 125`. `CHX751` (header order Hauteur, Longueur, Largeur) gives
  `inner_length_mm 150`, `inner_width_mm 150`, `inner_height_mm 410`.
* **[confirmed]** Ranges are not numbers: `CVE30201525` has `15-25` as its height, so it has
  `inner_length_mm 300` and `inner_width_mm 200` but **no** `inner_height_mm`. The raw value is kept
  as an attribute. Values such as `0-4` (soufflet) and `de 6 à 14,5` never become the first number.
* **[confirmed]** Typography: `µ`, `€`, `°` and `—` come as entities; lxml decodes them. The name
  of `ciseaux-antiadhesifs-fiskars` has a double space in the JSON-LD: the `h1` is used, with the
  whitespace collapsed.

## 9. Edge cases seen in the saved pages

* A family page with the lead removed: `UnexpectedPageError` (never an empty family).
* A family page whose cards are fewer than its lead count: the listing is returned with the
  expected count, so the engine flags the run incomplete.
* A product page truncated before `</html>`, a JSON error body (`pr_404`, Scrape.do 502) or a
  home or promotions page: `UnexpectedPageError`.
* A product page without a `table.product-formats` or without rows: `UnexpectedPageError` or
  `PageParseError`.
* Lowercase and uppercase paths (`/PR`) give the same URL and the same references.
* A variant whose price header is `Prix du pack` (per-pack table) is divided by the pack size.
* Banned categories: a banned family page is skipped by the engine. Products of a banned category
  are discarded after fetch: their product pages are still requested (the plan lists every
  product), so banning a category does not save credits on a full sync.

## 10. Multi-variant pages in the engine (change of this work)

* **[confirmed]** `CompetitorAdapter` gains two non-abstract methods, `parse_products(page)` and
  `parse_price_pages(page)`. The default returns the single product of `parse_product` /
  `parse_prices`, so Antalis, Packdiscount, Cenpac and the toy adapter do not change.
* **Catalog sync**: each variant of a page is stored in its own transaction and its own failure
  boundary (a broken row does not lose its siblings). `pages_fetched` counts pages;
  `products_seen`, `products_created` and `products_updated` count variants. The check of the
  listing's reference against the page runs only on single-product pages.
* **`--max-products`** counts **product pages**, not products: a page of several variants counts
  once. The CLI help says so.
* **Price refresh**: the selected products are grouped by URL (order kept): each URL is fetched
  once, and each variant takes its own price snapshot. If a variant has disappeared from its page,
  that product fails with the identity-mismatch error and the others succeed (run `partial`).
  `products_seen` counts products.
* **Estimates**: the number of requests for the catalog sync and the price refresh counts distinct
  URLs (pages), not products. For the other adapters URL and product are 1:1, so nothing changes.
* **`--limit`** of price refresh counts **products** (variants), selected in SQL before the
  grouping; it does not count pages.

## 11. Known limits

* **[open] Tier labelling on the 41 variants with tiers below the order step** (section 7). On
  `EXK23354` the page labels its first tier, quantity 0 to 99 at 0.30 HT per piece, as `1 boîte`
  (one box). The script prices one box of 250 pieces at the 200-499 tier (0.27 HT per piece). The
  page alone does not say which of the two a customer pays for a box of 250: the real cart could
  not be checked, because no call that adds to the cart was made. The current rule (script, 0.27)
  is kept, and the published tiers stay in `metadata.site_tiers`. The difference is 3 to 10 % on
  the first-tier price of the affected variants, and the rule touches about 14 % of the 288 variants. Switching to "published first tier" is a one-function change in
  `price_snapshot` (`adapters/carton/prices.py`): keep `min_quantity = mi` and do not drop the
  tiers.
* **Resume after a crash inside a page** (**handled**, test `test_resume_after_a_crash_between_two_variants_stores_the_unsaved_ones`):
  `catalog-sync --resume-hours N` skips a product page whose products were synced less than N hours
  ago. All variants of a page share its URL, so a crash between two variant transactions could leave
  a page partly stored, and a resume used to skip it. Each stored variant now records the variant
  count of its page (`extra.page_variants`, written only for a page of several variants: absent means
  one), and a page is skipped on resume only when all its variants are stored and recent; otherwise it
  is fetched again (one request). This holds for a product page given as a root too (the crawl has
  already fetched it, but it is not stored again), and the cost estimate counts partly stored pages as
  to fetch. Products stored before this change have no count and count as single products, so a page
  cut short by a crash before this change is still skipped by a resume within N hours of the upgrade.
* **Price comparison** (**[open]**): the price position uses the lowest-quantity tier. For carton.fr
  that tier starts at the pack size (10 to 480 pieces), while Antalis's starts at its own minimum.
  No engine change is planned for this.
* **Automatic schedule** (**[open]**): `WORKER_COMPETITORS` (default `antalis_fr`, set in Coolify)
  does not include `carton_fr` by design, so nothing runs by itself. The recommended step is a first
  manual sync, then a review of the matching, then adding it to the list.
* **One unusable variant row** (no usable price tier, `PageParseError` in `prices.py`) is skipped by
  `parse_products` and `parse_price_pages`: its siblings are stored, and each carries the warning
  `variant skipped, unusable row (...)`. The page fails (`PageParseError`) only when no variant is
  usable. The skipped variant is not stored (nor refreshed) until its row is readable again.
* **A failing root** of a multi-root run (for example several `--root-url`) is an item `failed` or
  `not_found` and makes the run `partial`; the other roots are still crawled. The run is `failed` only
  when no root could be read (the plan alone, in the default config).
* **First manual full sync after deploy**: check it before anything runs by itself. Completeness
  (288 variants stored, 74 product pages and 40 family pages fetched, run complete), missing flagging
  (no product marked missing unless the run is complete) and parent links (each category's parent
  from its breadcrumb, sub-families under their top family).
* Only the public prices (HT) are read. No quote-only product exists on the site today; a row
  without price would have to become `price_found = False` if the site changes.
* Products of banned categories are still requested (section 9).
* Not in the data: GTIN, EAN, the real brand, the stock quantity.

## 12. Validation (2026-11-03)

* **[confirmed]** Scratch check on the 74 saved product pages (outside the repo): 74 pages, 0
  errors, **288 variants**, **36 unavailable**, 288 distinct references, no duplicate; 41 variants
  with at least one dropped tier; 19 variants priced per pack; 1 row rebuilt without `data-tarifs`
  (`CLH1303030`); the 2 cross-sell rows dropped (`DUL1810`, `DUL1910`).
* Tests: `tests/test_carton_parsers.py` (URLs, classification, plan and family pages, variants,
  tier values, on the saved pages in `tests/fixtures/carton/`) and `tests/test_multi_variant_engine.py`
  (the engine change, on a toy adapter with several variants on one URL), and the resume after a
  crash inside a page (section 11) in `tests/test_carton_engine_db.py`. Not yet written: a carton
  end-to-end test in `tests/test_engine_db.py`.
* **Not done yet**: the live integration run on Scrape.do (planned budget about 80 credits, with
  the plan, the edge families and the price refresh of 9 products, then an idempotence run). It is
  run only on the development database, never a full product sync. Its results will be recorded
  here.

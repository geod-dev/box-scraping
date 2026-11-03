# carton.fr fixtures

Raw HTML returned by Scrape.do (plain request, no rendering) for www.carton.fr, captured in
2026-11. They are the target pages only: no Scrape.do token, headers or cookies.
The URL column is the one the adapter is given in the tests.

| file | raw sample | URL | what it shows |
|---|---|---|---|
| `plan.html` | `plan.html` | https://www.carton.fr/plan-du-site | the catalog root: 8 top families, 32 sub-families, 74 product links |
| `home.html` | `home.html` | https://www.carton.fr/ | home page: not a catalog page |
| `cms_promotions.html` | `c_promo.html` | https://www.carton.fr/promotions-cartons/c | CMS page: not a catalog page |
| `family_top_cartons.html` | `f_cartons.html` | https://www.carton.fr/cartons/f | top family, 25 products in stock, breadcrumb Accueil only |
| `family_top_cartons_slash.html` | `f_cartons_slash.html` | https://www.carton.fr/cartons/f/ | same page with a trailing slash |
| `family_sub_cutter.html` | `f_cutter.html` | https://www.carton.fr/cutter/f | sub-family, 2 products (the blade product is not listed here) |
| `family_empty_etiquettes_autocollantes.html` | `f_etiquettes_autocollantes.html` | https://www.carton.fr/etiquettes-autocollantes/f | sub-family with no product ("Aucun produit") |
| `family_empty_semi_automatique.html` | `f_semi_auto.html` | https://www.carton.fr/boite-en-carton-a-rabats-avec-fond-semi-automatique-sans-adhesif/f | empty sub-family, breadcrumb under Cartons |
| `family_sub_palettisable.html` | `f_boite-en-carton-palettisable.html` | https://www.carton.fr/boite-en-carton-palettisable/f | sub-family with 1 product ("1 référence") |
| `product_rabats_simple_cannelure.html` | `pr_rabats_simple.html` | https://www.carton.fr/boite-en-carton-a-rabats-simple-cannelure/pr | 17 variants, 3 quantity bands, 5 images |
| `product_rabats_simple_cannelure_upper.html` | `pr_upper.html` | https://www.carton.fr/boite-en-carton-a-rabats-simple-cannelure/PR | same family requested with an upper-case slug |
| `product_format_long_row_without_data.html` | `pr2_boite-en-carton-format-long-a-grande-ouverture-double-cannelure.html` | https://www.carton.fr/boite-en-carton-format-long-a-grande-ouverture-double-cannelure/pr | a row without `data-tarifs` (rebuilt from the table), 3 variants |
| `product_bouteilles_partial_unavailable.html` | `pr_boite-d-expedition-pour-bouteilles.html` | https://www.carton.fr/boite-d-expedition-pour-bouteilles/pr | 6 variants, 2 unavailable, Info column text in the titles |
| `product_cutter_with_crosssell.html` | `pr2_cutter-a-lame-retractable.html` | https://www.carton.fr/cutter-a-lame-retractable/pr | a cross-sell row of another family (DUL1810) is dropped |
| `product_cutter_securite_with_crosssell.html` | `pr_cutter.html` | https://www.carton.fr/cutter-de-securite-fiskars-pro/pr | a cross-sell row of another family (DUL1910) is dropped |
| `product_lames_plan_only.html` | `pr2_lames-pour-cutter-fiskars.html` | https://www.carton.fr/lames-pour-cutter-fiskars/pr | the blade family: its two rows are its own (DUL1810, DUL1910) |
| `product_gaine_two_tables.html` | `pr2_gaine-filet-de-protection-en-mousse.html` | https://www.carton.fr/gaine-filet-de-protection-en-mousse/pr | two `table.product-formats` on one page, second one with `prdcol-N` classes |
| `product_film_two_tables.html` | `pr2_film-etirable-manuel-mini-bobine.html` | https://www.carton.fr/film-etirable-manuel-mini-bobine/pr | two tables with two different tier sets, roll length in metres |
| `product_sachet_zip_price_per_pack.html` | `pr_sachet-plastique-transparent-a-fermeture-zip.html` | https://www.carton.fr/sachet-plastique-transparent-a-fermeture-zip/pr | "Prix du pack": prices per pack of 100 bags, divided by the pack size |
| `product_pochettes_price_per_box.html` | `pr2_pochettes-porte-documents-adhesive-transparente.html` | https://www.carton.fr/pochettes-porte-documents-adhesive-transparente/pr | "Prix de la boite": prices per box of 1 000 pouches |
| `product_papier_de_soie_unavailable.html` | `pr2_papier-de-soie.html` | https://www.carton.fr/papier-de-soie/pr | single unavailable variant, 3 tiers below the minimum order quantity |
| `product_enveloppe_kraft_tiers_below_pack.html` | `pr2_enveloppe-d-expedition-en-papier-kraft-avec-rabat-adhesif.html` | https://www.carton.fr/enveloppe-d-expedition-en-papier-kraft-avec-rabat-adhesif/pr | order step 250, two tiers below it, gusset range `0-4` |
| `product_couverture_single_variant.html` | `pr_couverture-de-protection.html` | https://www.carton.fr/couverture-de-protection/pr | single variant, order step 2 |
| `product_alveole_accent_slug.html` | `pr_alveole.html` | https://www.carton.fr/papier-alv%C3%A9ole-en-boite-distributrice/pr | accented slug (percent-encoded URL), pallet quantity 99 |
| `product_marqueur_pack_of_12.html` | `pr_marqueur-permanent.html` | https://www.carton.fr/marqueur-permanent/pr | pack of 12 as order step, colour attribute |
| `product_palettisable_info_first.html` | `pr_boite-en-carton-palettisable.html` | https://www.carton.fr/boite-en-carton-palettisable/pr | 8 variants, "Info" column before "Dimensions", outer dimensions |
| `product_hauteur_variable_ranges.html` | `pr2_boite-en-carton-a-rabats-a-hauteur-variable-double-cannelure.html` | https://www.carton.fr/boite-en-carton-a-rabats-a-hauteur-variable-double-cannelure/pr | height cells as ranges (`15-25`), not numbers |
| `scrapedo_502_rotation_failed.json` | `pr_404.html` | any (the sample asked `xxx-inexistant/pr`) | Scrape.do JSON error body (502 ROTATION_FAILED, not charged): not HTML |

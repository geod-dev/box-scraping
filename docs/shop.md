# The shop (Shopify)

The reference products (Antalis) are sold in a Shopify store. The scraper keeps the store up to
date through the Shopify Admin GraphQL API (version `2026-10`), with three worker tasks of the
Antalis competitor (console: Antalis page and Planning; API: `POST /api/v1/competitors/antalis_fr/jobs`):

| task | sends | from |
|---|---|---|
| `shop_export` | the products: texts, images, technical sheets, collections, SKU, weight | the scraped catalog |
| `shop_price_update` | the selling prices (and the unit cost) | the saved pricing rule ([scraper.md](scraper.md#pricing-rule-and-task-shop_price_update-selling-prices-of-the-shop)) |
| `shop_stock_update` | the available quantities | the latest answers of the Antalis API (task `api_price_refresh`) |

A usual day on the Planning page: price refreshes of the competitors and the Antalis API at night,
then `shop_price_update` and `shop_stock_update` in the morning; `shop_export` when products are
added to the shop (or weekly, to follow the catalog changes).

## Setting up the store

1. Create the store, then an app with Admin API access to it:
   * **custom app** of the store admin (Settings > Apps > Develop apps), which gives a permanent
     Admin API access token (`SHOPIFY_ACCESS_TOKEN`); or
   * **app of the Dev Dashboard** in the same organization as the store: its client ID and secret
     (`SHOPIFY_CLIENT_ID`, `SHOPIFY_CLIENT_SECRET`); the scraper exchanges them for 24 h tokens.
2. Access scopes: `write_products`, `write_inventory`, `read_locations`, `write_publications`,
   `write_files`.
3. Environment of the worker (Coolify > Environment variables, or `.env` locally):
   `SHOPIFY_STORE` (`my-store` or `my-store.myshopify.com`) and the credentials above. Optional:
   `SHOPIFY_API_VERSION`, and `SHOP_PUBLIC_URL` for the console's link to the storefront.
4. Check: `uv run catalog-scraper shop-check` prints the store, whether its prices include VAT,
   the location used for the stock and the sales channels.
5. In the store admin: taxes (France, 20 %), shipping, payments, legal pages, theme.

Without the credentials the shop tasks are listed as unavailable (`shop_export_not_configured`).

## What goes where

| scraped | in Shopify |
|---|---|
| title, short and long description | title, description (HTML, escaped) |
| characteristics | a table in the description |
| technical sheets (PDF) | files hosted by Shopify, linked from the description ("Documentation") |
| images | product media, downloaded by Shopify from the Antalis URLs; sent again only when they change |
| category path | one collection per level (`category_skip_levels` top levels skipped), handle made of the path names; the leaf is the product type |
| brand | vendor ("Sans marque" is left empty) |
| reference | SKU (`sku_prefix` + reference), metafield `antalis.reference` |
| sales unit, minimum quantity, step | metafields `antalis.sales_unit`, `antalis.min_quantity`, `antalis.quantity_step` |
| product page | metafield `antalis.source_url` |
| weight | variant weight |

Each product has a single variant (option `Title` / `Default Title`): one unit in the shop is
one sales unit of Antalis, at the price of that unit.

* **Identity**: `shop_listings` keeps the Shopify ids of each exported product. A product the
  store already sells under the same SKU is adopted instead of duplicated, and a product deleted
  in the store is created again by the next export (`products_relisted`).
* **What the export owns**, rewritten every time: everything in the table above, including the
  product's manual collections (group products yourself with smart collections).
* **What the store owns**: the status and the price. A new product is a **draft** at the scraped
  e-shop price (placeholder) and is published on every sales channel, so that activating it in the
  admin is enough. `activate` publishes (status active) the products that have a price;
  `update_prices` rewrites the placeholder price. A product without price is never activated.
* New collections are published on every sales channel; an existing one with the same handle is
  only linked.

## Prices

`shop_price_update` sends the price of the pricing rule to every listed product whose price
changed since the last one sent (`shop_prices`), with the Antalis customer price as the unit cost
when the API gave one. The store shows prices with or without VAT (`shop.taxesIncluded`): the
matching amount is sent, **rounded to the cent**. A sales unit cheaper than a few euros loses
precision (0.0924 EUR a sheet becomes 0.09 EUR): sell such products by the pack.

## Stock

The Antalis API answers, for the asked quantity (one sales unit) and the next working day,
whether it is available. `shop_stock_update` turns the latest answer of each listed product into
an available quantity at the store's primary location:

| Antalis answer | quantity |
|---|---|
| `Y` (available) | `in_stock_quantity` (1000): the API confirms the asked quantity, not a stock level |
| `P` (partial) | the quantity available on the requested date (the later lines say when the rest comes) |
| `N`, or the line refused with `0016` (not available) | 0 |
| no answer, another error (e.g. `0001`) | unchanged |

Products are created **untracked**, hence always sellable. The first quantity sent to a product
turns tracking on (no sale beyond the stock); until the Antalis API answers, products stay
untracked. A quantity equal to the one last sent is not sent again (`force` sends it anyway).

## Code

| | |
|---|---|
| `src/competitor_catalog/shop/model.py` | what is written to the shop, and the port `ShopGateway` the tasks use |
| `shop/listing.py` | a scraped product turned into a `Listing` (pure) |
| `shop/config.py` | `options.shop_export` |
| `shop/shopify.py`, `shop/shopify_client.py` | the Shopify adapter: GraphQL documents, then transport (auth, throttling, retries) |
| `services/shop_export.py`, `shop_prices.py`, `shop_stock.py` | the three tasks; `shop_tasks.py` what they share |

Tests use an in-memory shop (`tests/shop_fakes.py`) for the tasks and a fake Admin API
(`tests/test_shopify.py`) for the adapter.

**To check on the first real store** (the documentation does not settle them): the default
option of a single-variant product, that an update of the product leaves its variant alone,
the argument of `collectionCreate`, and the error codes of a deleted product. `shop-check`, then
an export of a few references, shows them.

# Competitor catalog API: guide for client/frontend developers

This directory is everything needed to build a client (for example a web frontend to
search products, manage the scraping workers and review the product matching) without
reading the backend code:

| File | Content |
|---|---|
| `README.md` | this guide: concepts, conventions, workflows, what to show in a UI |
| `openapi.json` | the exact OpenAPI 3.1 schema (every endpoint, parameter and response model); generate a typed client from it, e.g. `npx openapi-typescript docs/api/openapi.json -o src/api/schema.d.ts` |

Interactive docs are served by the API itself: `GET /api/v1/docs` (Swagger UI) and
`/api/v1/redoc`. `openapi.json` is regenerated with `uv run catalog-scraper export-openapi`;
a test fails when the committed file is out of date.

## Base URL, authentication, CORS

* Production: `https://api-haoyfwryqzh3rskh66g9evxy.185.252.233.123.sslip.io/api/v1`
  (Swagger UI: `/api/v1/docs`). Local: `http://localhost:8000/api/v1`
  (`uv run catalog-scraper api`).
* Every endpoint except `GET /health` requires the API key: header `X-API-Key: <key>` (or
  `Authorization: Bearer <key>`). A missing or wrong key gives `401 unauthorized`. The key is
  a server secret (`API_KEY`): a browser frontend should get it from its own backend or from
  a build-time/private setting, never commit it.
* CORS is open (`*`) unless the server sets `CORS_ORIGINS`.

## Conventions

* **JSON everywhere.** Timestamps are ISO 8601 in UTC (`2026-10-19T09:56:26.286370Z`).
* **Decimals are strings** (`"price": "0.5300"`, `"quantity": "1000"`) so prices stay
  exact; parse them with a decimal library, or `Number()` for display only.
* **Lists are paginated**: `?limit=50&offset=0` (limit 1-500) and return
  `{"items": [...], "total": 123, "limit": 50, "offset": 0}`. Exceptions returning plain
  arrays: `GET /competitors`, `GET /categories/tree`, the `/products/{id}/prices*` endpoints.
* **Repeatable filters** are passed several times: `?status=failed&status=not_found`.
* **Errors** always have this shape, with a stable `code` to switch on:

  ```json
  {"error": {"code": "worker_busy", "message": "antalis_fr already has a running catalog_sync job (#12)", "details": {"job_id": 12}}}
  ```

  | HTTP | code | meaning |
  |---|---|---|
  | 401 | `unauthorized` | missing/invalid API key |
  | 404 | `not_found` | unknown resource or route |
  | 409 | `worker_busy` | the competitor already has an active job (`details.job_id`) |
  | 409 | `catalog_required` | price refresh or matching refused: no full catalog sync yet (products not parsed) |
  | 409 | `matching_reference` / `reference_catalog_required` / `reference_missing` / `matching_not_configured` | matching refused: the competitor is the reference (Antalis) / Antalis has no full catalog sync / Antalis not in database / no `VOYAGE_API_KEY` on the server |
  | 409 | `ai_review_not_configured` | Jev review refused: no `TYPESAFE_API_KEY` on the server |
  | 409 | `api_pricing_unsupported` / `api_pricing_not_configured` | API price refresh refused: the competitor has no pricing API / no `ANTALIS_API_USER`, `ANTALIS_API_PASSWORD` on the server |
  | 409 | `competitor_disabled` / `competitor_not_configured` | competitor cannot run jobs |
  | 409 | `worker_idle` | stop/pause/resume while the competitor has no active job |
  | 409 | `job_not_active` / `job_not_running` / `job_not_paused` / `job_stopping` / `job_not_restartable` | invalid job transition |
  | 409 | `nothing_to_retry` | retry-failed on a run without failed page |
  | 409 | `job_active` / `run_active` | cannot delete something still running |
  | 409 | `conflict` | uniqueness violation (same product reference/URL, same category URL) |
  | 404 | `match_not_found` | the product has not been matched yet |
  | 422 | `validation_error` | invalid body/query (`details` = list of field errors) |
  | 422 | `invalid_options`, `invalid_parent`, `invalid_category`, `invalid_product`, `invalid_filter` | semantic validation |
  | 422 | `invalid_antalis_product`, `antalis_product_required` | matching decision: the chosen product is not an Antalis product / nothing proposed to validate |
  | 500 | `internal_error` | bug: see server logs |
  | 502/503 | `scrapedo_unavailable` / `scrapedo_not_configured` | `GET /scrapedo/account` only |

## Concepts

### Competitors

A competitor (e.g. `antalis_fr`, "Antalis France") is a website we scrape. Competitors come
from configuration files on the server: they are read-only through the API. A competitor is
addressed by its `key` (or numeric `id`) in URLs. `GET /competitors` returns, for each:

* `last_full_catalog_at` / `last_full_catalog_status`: last time the **whole** catalog was
  scraped (`succeeded`, or `partial` = whole catalog crawled but some pages failed);
* `last_price_refresh_at`: last finished price refresh;
* `stats`: categories, active/missing products, price observations, last price observed;
* `worker`: the competitor's worker (below).

### Workers and jobs

Each competitor has **one worker slot**. A worker executes one **job** at a time; a job is
one **task**:

| task | what it does | allowed when |
|---|---|---|
| `catalog_sync` | crawls every category/listing page, then every product page: creates/updates categories and products (details, characteristics, images) and records current prices; at the end of a complete full sync, products no longer listed are flagged `missing` | no active job |
| `price_refresh` | visits the known product pages (one request per page: products sharing a page, such as carton.fr variants, cost one), records their current prices and re-parses their details from the same page (no extra request; `update_details: false` = prices only). Fast: no category crawl | no active job **and** a full catalog sync was done (`last_full_catalog_at` set) |
| `api_price_refresh` | Antalis only (competitors with `options.api_pricing`; absent from `worker.tasks` otherwise): asks the Antalis pricing web service for the prices of our customer account, 100 products per request, and stores them as `api_price` (`GET /products/{id}/api-prices`), next to the scraped prices, which are kept. No page fetched, no credit. Options: `category`, `references`, `skip_fresh_hours`, `include_missing`, `include_failed` (`false`: leave out the products whose latest API answer was an error or had no price), `limit` | no active job, a full catalog sync, credentials set on the server |
| `ai_review` | Jev (TypeSafe) reviews the matches in `needs_review`: each one is sent with the product and its 5 best candidates; Jev validates or rejects it alone when certain enough (`decided_by: "bot:jev-latest"`, `decided_by_bot: true`), else it stays for a human with Jev's suggestion as an `ai_reviewed` event in its history. Options: `product_ids`, `category_id`, `limit`, `threshold` (0.5-1, default 0.75), `dry_run`. No page fetched, no credit | not the reference catalog, no active job, `TYPESAFE_API_KEY` set on the server |
| `shop_export` | Antalis only (competitors with `options.shop_export`; absent from `worker.tasks` otherwise): creates or updates products in the Shopify store with everything scraped: texts, characteristics, images, technical sheets, collections, brand, SKU, weight, sales unit ([shop.md](../shop.md)). New products are drafts with the scraped price as a placeholder. Options: `references` (Antalis product numbers, up to 5000), `category`, `limit`, `include_missing`, `activate`, `update_prices`. Only products with an Antalis customer price (pricing API) are exported. References not scraped, or without API price, are listed in `counters.not_found_references` (job `partial`). No page fetched, no credit | no active job, `SHOPIFY_STORE` and its credentials set on the server |
| `shop_price_update` | Antalis only (like `shop_export`): computes the selling prices with the saved pricing rule (`/pricing/settings`, previewed with `POST /pricing/preview`) and sends the changed ones to the products listed in the shop. Options: `references`, `limit`, `force`. No page fetched, no credit | no active job, shop credentials set on the server |
| `shop_stock_update` | Antalis only (like `shop_export`): sends the latest availability answered by the Antalis API (`api_price_refresh`) as stock of the products listed in the shop ([shop.md](../shop.md#stock)); products without an answer keep their stock. Options: `references`, `limit`, `force`. No page fetched, no credit | no active job, shop credentials set on the server |
| `matching` | associates the competitor's products with Antalis products (see [Product matching](#product-matching)); no web page is fetched | not Antalis itself, no active job, a full catalog sync of the competitor **and** of Antalis, `VOYAGE_API_KEY` set on the server |

Rules enforced by the server (also by the database):

* **never two jobs on the same competitor**, whatever their tasks (409 `worker_busy`);
* **nothing runs by default**: jobs only start when requested (`POST .../worker/start`), or
  from a recurring schedule (`/api/v1/schedules`, Planning page); such jobs have
  `requested_by: "schedule:<id>"` and `schedule_id`.
* different competitors can run at the same time.

The job lifecycle (`job.status`):

```
                  start              claimed by the worker (a few seconds)
   (none) ──────────────▶ queued ───────────────────────────▶ running ◀──────┐
                            │ stop                              │  │  pause   │ resume
                            ▼                                   │  ▼          │
                        cancelled                               │ paused ─────┘
                                                                │  │ stop
             ┌───────────────┬───────────────┬─────────────────┬┴──┴──────────────┐
             ▼               ▼               ▼                 ▼                  ▼
         succeeded        partial          failed          cancelled         interrupted
     (all pages OK)  (finished, some   (fatal error,     (stopped by a    (worker restarted
                      pages failed or   e.g. site down,   user)            or redeployed while
                      limited options)  crash, 50 page                     the job ran or was
                                        failures in a row)                 paused)
```

Active statuses: `queued`, `running`, `paused`. Final: the others.

The **worker state** (`GET /competitors/{key}/worker` → `state`) is what a UI should show:

| state | meaning | actions to offer |
|---|---|---|
| `idle` | no active job | start (per `tasks.<task>.allowed`) |
| `queued` | job created, waiting for the worker process | stop |
| `running` | scraping | pause, stop |
| `pausing` | pause requested, finishing the current page (≤ ~15 s) | stop |
| `paused` | holding; keeps its place and the slot | resume, stop |
| `resuming` | resume requested, restarting (≤ ~2 s) | stop |
| `stopping` | stop requested, finishing the current page | (none) |

`tasks` tells which task can be started now and why not:
`{"catalog_sync": {"allowed": true, "reason": null}, "price_refresh": {"allowed": false, "reason": "catalog_required"}}`
(reasons: `worker_busy`, `catalog_required`, `competitor_disabled`; for `matching` also
`matching_reference`, `reference_catalog_required`, `reference_missing`,
`matching_not_configured`).

Notes:

* A pause keeps everything in memory: it does not survive a server restart/redeploy (the
  job then ends `interrupted`).
* **After a redeploy, interrupted jobs restart by themselves**: the new worker queues a job
  continuing each one (`requested_by: "auto_resume"`, `resumed_from_job_id` = the
  interrupted job, notification `job_auto_resumed`), unless the server sets
  `WORKER_AUTO_RESUME=false`. The work already done is skipped: a catalog sync replays the
  category pages already fetched from the database (no request) and only fetches what is
  left, so its progress bar moves fast through the part already done.
* **Restart button**: `POST /jobs/{id}/restart` on an `interrupted`, `failed` or `cancelled`
  job does the same on demand (409 `job_not_restartable` otherwise).
* **Retry button** on a run with failed pages: `POST /runs/{id}/retry-failed` refetches only
  the failed pages of that run (409 `nothing_to_retry` when there is none). For a catalog
  run it also covers products that could not be created and failed category pages.
* Requests are sequential with a minimum delay between request starts (Antalis: 4 s,
  Packdiscount: 0.5 s), so a full Antalis catalog sync takes hours (~2 800 requests ≈ 3 h);
  a price refresh of ~2 300 products ≈ 2.5 h. Cenpac (3 s ± 1 s jitter): a full sync ≈ 15 000
  requests (≈ 12.5 h), a price refresh ≈ 12 500 requests (≈ 10 h). carton.fr (2 s ± 0.5 s): a full sync ≈ 115 requests (≈ 5 min), a price refresh ≈ 74 requests (≈ 3 min): its product pages hold several variants each, so a refresh fetches each page once.
* `GET /health` → `worker.online` says whether the worker process is alive. When it is
  false, jobs can be queued but will not start: show a warning.

### Progress, estimates

A job carries `step`, `step_label`, `step_done`, `step_goal` and a `progress` object:

```json
{
  "percent": 37.4,                       // null while the total is unknown
  "requests_done": 1012,                 // pages fetched so far (unit of work = 1 HTTP request)
  "requests_total": 2706,
  "requests_total_is_estimate": true,    // true until every step's goal is known exactly
  "seconds_per_request": 10.4,
  "seconds_per_request_measured": true,  // false = from history/config, true = measured live
  "elapsed_seconds": 10580,
  "paused_seconds": 120,
  "eta_seconds": 17620,                  // remaining time; null when unknown
  "estimated_finish_at": "2026-10-19T21:12:00Z",  // null while paused
  "errors": 3,                           // failed pages so far
  "steps": [
    {"name": "crawl_listings", "label": "Crawling category/listing pages", "status": "done", "done": 512, "goal": 512, "pending": 0},
    {"name": "sync_products", "label": "Syncing product pages (details + prices)", "status": "running", "done": 500, "goal": 2194, "pending": null},
    {"name": "finalize", "label": "Finalizing", "status": "pending", "done": 0, "goal": null, "pending": null}
  ]
}
```

Steps per task: `catalog_sync` = `crawl_listings` → `sync_products` → `finalize`;
`price_refresh` = `refresh_prices`; `api_price_refresh` = `fetch_api_prices` (unit: one product); `matching` = `detect_changes` → `embed` (texts sent to
Voyage AI; the unit of work is one text) → `match` (one product scored) → `finalize`. While crawling listings the number of listing pages is
not known yet: the total is estimated from the last full catalog sync (or the configured
catalog size) and is at least `done + pending` (pages already discovered).

`counters` holds the raw run counters (`pages_fetched`, `pages_failed`, `categories_seen`,
`products_seen`, `products_created`, `products_updated`, `products_failed`,
`products_without_price`, `observations_created`, `products_marked_missing`,
`credits_used`, ...).

**Before starting**, `POST /competitors/{key}/worker/estimate` (same body as start) returns
`{requests, seconds, credits, listing_pages, products, embeddings, seconds_per_request, basis[]}` where
`basis` explains each figure in plain text. `GET /competitors/{key}` includes `estimates` for
both tasks with default options. A job also keeps its initial `estimate`.

### Scraped data

* **Categories**: per-competitor hierarchy (`parent_id`, `depth`, `kind`: for Antalis
  `cat`/`sub`/`plp`/`pdp`), `status` `active` | `missing`, `role` `main` | `extra` (see
  [Main and extra categories](#main-and-extra-categories)). `GET /categories/tree?competitor=`
  returns the nested tree with product counts, ideal for a sidebar.
* **Products**: one row per competitor reference (`catalog_reference`; identity
  `identity_key` = `ref:<reference>`). Fields: `title`, `brand`, `description`,
  `long_description`, `attributes` (characteristics as shown on the site:
  `[{"label", "value", ...}]`), `normalized_attributes` (canonical keys, numbers in mm/g/m²:
  `{"length_mm": 305, "color": "Brun", ...}`), `images`, `extra`, `status`
  (`missing` = no longer listed), `url` (competitor page), timestamps.
* **Price observations**: append-only history. One capture (`capture_id`) = all quantity
  tiers read on a page at one time. A tier: `price` (excl. tax for Antalis: `tax_mode`),
  `currency`, quantity band `min_quantity` ≤ q < `max_quantity` (or ≤ when
  `max_inclusive`; null = open), `quantity_unit`, `price_basis` (`unit` = price per
  `price_unit_quantity` × `price_unit`, e.g. per 1 000 sheets), `metadata.displayed`
  (`false` = the site shows "price on request"; value from structured data only).
* **API prices** (`api_price` on products, `GET /products/{id}/api-prices`): the answers of a
  competitor's pricing API (Antalis customer prices), separate from the scraped observations.
  `unit_price` excl. tax for `price_quantity` `price_unit` (Antalis unit code: `ST` piece, `ZSH`
  sheet, `ROL`, `KAR`, `ZBX`...), `discount_percent` off the list price, line totals for
  `requested_quantity`, `available` (Y/N/P); `error_code` set = the API did not price the product
  (`0004` unknown product...) and `unit_price` is null.
  `GET /products?api_price=priced|not_priced|never` filters on the latest answer (priced = above 0;
  not_priced = refused or 0), `sort=api_price` sorts by API price per unit (unpriced last), and
  `GET /products/facets` counts the three states in `api_prices`.
* **Runs**: one per executed operation (a job has `scrape_run_id`); **run items**: the
  outcome of every page (`succeeded`, `failed`, `not_found`, `no_price`, `skipped`) with
  `error_type`/`error_message`/`http_status`. `GET /run-items?status=failed` lists every
  scraping error.
* **Matching**: each competitor product is associated with an Antalis product, see
  [Product matching](#product-matching). `GET /products/{id}` has a `matching` summary for
  a competitor product and `match_count` (competitor products associated with it) for an
  Antalis product.

All of them have list/get/create/update/delete endpoints (runs and run items: read and
delete only; they are written by the worker). Deleting a product deletes its price history.
Manual edits may be overwritten by the next catalog sync (the site is the source of truth).

### Main and extra categories

Some sites show a product in several categories. Packdiscount files each family in one
category (its own) and also lists it in merchandising categories: "Promotions",
"Vente à la palette", "Emballage écologique"... A product has **one** category
(`category_id`, `category_path`): its own. The other categories that show it **list** it.

* `role: "main"`: the category's subtree owns products. Every product belongs to exactly one
  main category: the main tree is the catalog without duplicates (counts add up).
* `role: "extra"`: the category's subtree owns no product but lists products of other
  categories. An extra category can sit below a main one (Packdiscount "Emballages
  E-commerce" › "Emballages textiles" is extra, its sibling "Vente par palette" is main), and
  its parent chain up to the root is kept (`parent_id`, `path`, `breadcrumb`).
* The role is computed by the catalog sync from what the site lists (no site flag is
  trusted); a category that owns nothing and lists nothing is `main` (e.g. just unbanned).
  Every category is `main` until the first catalog sync that records listings.

For a UI: build the main tree from the `main` nodes and an "extra categories" tree from the
`extra` nodes (keep their `main` ancestors as plain headers when needed). Both trees work the
same everywhere, because every "products of a category" feature includes the listed products:

* `GET /products?category_id=` and `/products/facets`: the products the category and its
  sub-categories own **and** list (`include_subcategories=false`: the category's own and the
  ones it lists itself).
* `GET /matching/*?category_id=`, `POST /categories/{id}/match`, a price refresh with
  `category`: same scope.
* `POST /categories/{id}/scrape`: the crawl also follows what the category lists, so scraping
  an extra category syncs the products it shows (they stay in their own category).
* Banning an extra category removes it and its listings, **not** the listed products (they
  belong to another category).

Counts: `product_count` (own products) and `subtree_product_count` (owned by the subtree) are 0
for an extra category; `listed_product_count` (tree and `GET /categories/{id}`) counts the
products the category and its subtree show, listed ones included: it is what
`GET /products?category_id=` returns, so use it as the count of an extra category. Filter with
`GET /categories?role=extra`. A product page has `listed_in`: the other categories that list it
(directly or through its family).

### Banned categories, category syncs and category matchings

A category that is not wanted (out of scope, not our market...) is **banned**, not deleted:
a plain `DELETE /categories/{id}` comes back with the next catalog sync, a ban does not.

* `POST /categories/{id}/ban` (`{"reason"?, "banned_by"?}`, 201): deletes the category, all
  its sub-categories, their products with their price history, their matches and match
  history. Matches of other competitors associated with (or proposing) a deleted product
  (banning an Antalis category) become `deprecated` with `antalis_product_deleted`. Returns
  the ban (`BannedCategory`): the category's own metadata (`name`, `url`, `external_id`,
  `kind`, `depth`, `breadcrumb`, `details`, `parent_url`, `parent_category_id` = current id of
  its parent if it exists, `category_id` = the id it had), `reason`, `banned_by`,
  `banned_at`, and `deleted` = `{categories, products, observations, matches,
  matches_deprecated}`. Refused (409) with `worker_busy` while the competitor has an active
  job, and with `matching_running` for an Antalis category while any matching job is active.
* From then on every catalog sync skips it: its page, every page below it (even reached
  through another path) and every product whose category or navigation path contains it
  (run items `skipped` with the warning `in a banned category`; run `stats.banned_listing_pages_skipped`,
  `stats.banned_products_skipped`). A banned sub-category of an unbanned category stays banned.
* `GET /categories/banned` (`competitor`, `q`, paginated, newest first) and
  `GET /categories/banned/{ban_id}`. `competitor.stats.banned_categories` counts them. Banned
  categories are not in `GET /categories` nor in the tree: to show them in a tree, place them
  under `parent_category_id`.
* `POST /categories/banned/{ban_id}/unban` (`{"scrape"?: false, "unbanned_by"?}`): recreates
  the category **empty**, under a **new id**, with the saved metadata and its parent, and
  forgets the ban. Returns `{"category": Category, "job": Job | null}`. With `"scrape": true`
  a catalog sync of the category is queued in the same call; if it cannot be queued
  (`worker_busy`...) nothing is unbanned (409).
* `POST /categories/{id}/scrape` (`{"max_products"?, "skip_products"?, "resume_within_hours"?}`,
  202, a `Job`): catalog sync of **this category only**: the crawl starts from its URL and
  follows its whole subtree (sub-categories, products, details, prices) and what it lists
  from other categories (extra categories), even when it is empty in the database. Same as `worker/start` with `{"task": "catalog_sync", "options":
  {"category_id": <id>}}`; same refusals (`worker_busy`...). It is never a full sync: nothing
  is flagged missing and `last_full_catalog_at` does not change. Its estimate counts the
  category's known subtree; for an empty category the size is unknown (`products: null`).
* `POST /categories/{id}/match` (`{"mode"?, "reembed"?}`, 202, a `Job`): matching of the
  competitor's products of this category and its sub-categories only (listed products
  included, see [Main and extra categories](#main-and-extra-categories)), against the whole
  reference catalog. Same as `POST /matching/competitors/{key}/run` with `category_id`; a
  category of the reference catalog is refused (`matching_reference`).

Jobs started this way carry `options.category_id`: show the category name next to the job.

### Notifications

Saved in the database, read/unread. Created by the worker for every job event and error:

| kind | level | when |
|---|---|---|
| `job_started` | info | a job started (message: estimate) |
| `job_paused` / `job_resumed` | info | pause/resume took effect |
| `job_succeeded` | success | finished, everything OK (message: summary, duration, credits) |
| `job_partial` | warning | finished, some pages failed or options limited the scope (`data.error_types`, `data.incomplete_reasons`) |
| `job_failed` | error | fatal error, or stopped by the safety guard (50 consecutive page failures) |
| `job_cancelled` | info | stopped by a user |
| `job_interrupted` | warning | the worker restarted while the job was running/paused |
| `job_crashed` | error | unexpected exception (`data.traceback`), followed by `job_failed` |
| `error_burst` | error | 10 pages failed in a row (site blocking, proxy outage...) |
| `page_errors` | error | digest of new page errors during a run, at most every 15 min (`data.errors`: url, status, error_type, message) |
| `matching_summary` | warning / success | end of a matching run: `data.needs_review` = products waiting for a human review, `data.totals` per status, `data.run` counters (warning when something needs review or is deprecated) |
| `job_auto_resumed` | info | an interrupted job was restarted automatically after a worker restart (`data.resumed_from_job_id`) |
| `job_auto_resume_stopped` | error | not restarted automatically: interrupted 3 times in a row after automatic restarts (crash loop?) |
| `matches_deprecated` | warning | matches became obsolete because a product changed (`data.count`, `data.by_reason`, `data.by_previous_status`, `data.matches[]`: match/product ids, title, previous status, reason) |
| `category_banned` | warning | a category was banned (`data.ban_id`, `data.category_id`, `data.url`, `data.deleted` counts) |
| `category_unbanned` | info | a banned category was recreated (`data.category_id` = its new id, `data.url`) |

Each notification: `id`, `created_at`, `level`, `kind`, `title`, `message`,
`competitor_id`, `job_id`, `scrape_run_id`, `data`, `read_at`, `read`. Endpoints: list
(`?unread=true`, `level`, `kind`, `competitor`, `job_id`, `since_id`), `unread-count`
(`{"unread": 3, "by_level": {"error": 1, "success": 2}}`), `POST /{id}/read`,
`POST /{id}/unread`, `POST /read-all` (optionally `competitor`, `level`, `up_to_id`),
`DELETE /{id}`.

### Live events (Server-Sent Events)

`GET /events` (header `X-API-Key`) is a `text/event-stream` that replaces polling. Named
events, JSON in `data:` (same schemas as the REST endpoints):

| event | data | when |
|---|---|---|
| `console.summary` | `{jobs, competitors, matching, notifications}` (below) | on connect, then whenever any part changes |
| `job.updated` | Job (as `GET /jobs/{id}`) | any change of an active job (at most ~1/s per job), and job creation |
| `job.finished` | Job | the job reached `succeeded`, `partial`, `failed`, `cancelled` or `interrupted` |
| `notification.created` | Notification | a new notification |
| `matching.updated` | MatchingSummary (as `GET /matching/summary`) | match counts of a competitor changed (run results, validate/reject/reset, matches becoming obsolete) |
| `competitor.updated` | Competitor (as `GET /competitors/{key}`, without config/estimates) | worker state or sync timestamps changed |

`console.summary`:

```json
{
  "jobs": [/* active jobs (queued/running/paused), newest first */],
  "competitors": [{"key": "antalis_fr", "name": "Antalis France", "enabled": true, "worker_state": "running", "job_id": 12}],
  "matching": {"needs_review": 313, "deprecated": 0},
  "notifications": {"unread": 5, "by_level": {"success": 3, "warning": 2}}
}
```

`matching` totals the non-reference competitors. The stream starts with `retry: 3000`, sends
a `: ping` comment every 15 s and flushes every event at once. The worker is another process:
the API reads the database every second (only while a stream is open), so an event arrives
up to ~1 s after the change. A job created and finished between two reads still gets its
`job.updated` then `job.finished`. A client too slow to read is disconnected; on reconnect it
receives a fresh `console.summary` (events missed meanwhile are not replayed: refetch the
lists you display). Not available as an MCP tool.

### Dashboard statistics

`GET /stats/overview?days=30` (1-366, today included; `tz=Europe/Paris` for local days,
default `UTC`):

* `daily`: one row per day, oldest first, zeros included: `observations` (price tiers
  captured), `products_created` (first seen), `products_marked_missing` (by the catalog syncs
  finished that day), `price_changes`, `credits_used` (runs started that day), `jobs_succeeded`,
  `jobs_failed`, `matches_auto` (engine results that became `auto_matched`),
  `matches_validated`, `matches_rejected`.
* `totals` over the period: `observations`, `products_created`, `credits_used`,
  `price_increases`, `price_decreases`, `jobs` (finished jobs by final status).
* `credits`: Scrape.do `monthly_limit` / `monthly_remaining` (cached ~60 s server-side,
  Scrape.do allows 10 calls/min). `renews_at` is always null (Scrape.do does not give it);
  all null with `error` when the key is not set or Scrape.do does not answer.
* `price_position`: per non-reference competitor, over the associated pairs (`auto_matched` or
  `validated`, both products active) whose latest from prices are comparable: same currency,
  both the price of one sales unit (`price_basis` `unit`, `price_unit_quantity` 1 or null),
  tax modes not known to differ. gap = (competitor - antalis) / antalis × 100: `cheaper`
  (gap ≤ -1), `same` (|gap| < 1), `pricier` (gap ≥ 1), `median_gap_percent`.

A **price change** is a capture whose from price (first tier) differs from the previous
capture of the product with the same currency, unit basis and tax mode (a change of unit is
not a price change). The same rule gives `price_trend` on products.

## Typical client flows

**Dashboard / worker panel**

1. `GET /health` (worker online?), `GET /competitors` (cards with state, last full catalog,
   stats), `GET /notifications/unread-count` (bell badge).
2. Start: `POST /competitors/antalis_fr/worker/start` with `{"task": "catalog_sync"}` or
   `{"task": "price_refresh"}` → `202` + the job (`status: "queued"`). Disable buttons from
   `worker.tasks`; still handle 409.
3. While `state` ≠ `idle`, poll `GET /competitors/antalis_fr/worker` every 2-5 s: progress
   bar from `job.progress.percent` (indeterminate when null), `step_label`,
   `requests_done/requests_total`, ETA, `errors`; the previous result is in `last_job`.
4. `POST .../worker/pause`, `.../worker/resume`, `.../worker/stop` (all `202` + job).
5. History: `GET /jobs?competitor=antalis_fr` (newest first); details of what was scraped:
   `GET /runs/{job.scrape_run_id}` and `/runs/{id}/items?status=failed`.

**Notifications**: poll `GET /notifications?since_id=<last id seen>` (or `unread-count`)
every 15-30 s; mark read on display.

Instead of polling (steps 3 and notifications), a console can keep one `GET /events` stream
open: see [Live events](#live-events-server-sent-events).

**Product search**

* `GET /products?competitor=antalis_fr&q=caisse carton&category_id=12&attr=length_mm:305&brand=Siat&status=active&has_price=true&sort=title&order=asc&limit=50`
  - `q`: every word must appear in title, references, brand or description (case-insensitive);
  - `category_id` includes sub-categories (`include_subcategories=false` to disable);
  - `attr=key:value` matches `normalized_attributes` exactly (JSON value: `305`, `"Brun"`
    or plain text), repeatable (AND);
  - `sort`: `title`, `reference`, `brand`, `created_at`, `updated_at`, `last_seen_at`,
    `last_price_observed_at`, `id`.
  Each item has `latest_price`: `{from_price, min_price, tiers, currency, tax_mode,
  price_unit, price_unit_quantity, quantity_unit, observed_at, displayed}` or null, and
  `price_trend`: `{previous_price, change_percent, changed_at}` = the last change of the from
  price (null if it never changed; also on `GET /products/{id}`).
* `GET /products/facets` (same filters) → brands, statuses and the most frequent values of
  each normalized attribute, with counts: build filter widgets from it.
* `GET /categories/tree?competitor=antalis_fr` for the category navigation.
* Product page: `GET /products/{id}` (adds `category_path`, `listed_in`, all `latest_prices` tiers,
  `attributes`, `images`, `long_description`), `GET /products/{id}/prices/history` (chart;
  `?quantity=` to follow one tier), `GET /products/{id}/prices/for-quantity?quantity=500`
  (price applicable to a quantity). `GET /products/price-series?ids=12,40,7` draws several
  products on one chart (points: `observed_at`, lowest `price` of that capture, `is_promotional`).
  `GET /products/by-reference/antalis_fr/503623` finds a
  product by reference.

## Product matching

Antalis is the **reference catalog**. Every product of the other competitors gets **one
match** (one row, whatever the number of reruns) linking it to the Antalis product that
corresponds to it best. A match is addressed by its **competitor product id**
(`/matching/products/{product_id}`).

**Statuses** (`status`), what to show:

| status | meaning | `antalis_product` | UI |
|---|---|---|---|
| `auto_matched` | associated automatically (score ≥ 90 and clearly ahead of the 2nd candidate) | set | "Automatic" badge; can still be validated/rejected |
| `validated` | associated by a human (`manual_choice=true`: another product than the engine's proposal) | set | "Validated" badge, `decided_by`, `decided_at`, `decision_comment` |
| `needs_review` | a proposal waits for a human (score 75-89, or ≥ 90 but ambiguous / conflicting) | null; see `proposed_antalis_product` | review queue |
| `no_match` | no acceptable Antalis product (score < 75 or every candidate incompatible) | null; `proposed_antalis_product` = closest one, if any | "No equivalent" |
| `rejected` | a human confirmed there is no equivalent; the rejected products are never proposed again | null | "Rejected" badge |
| `deprecated` | the competitor or the Antalis product changed (or disappeared) since: rerun needed | **kept as it was**, `previous_status`, `deprecated_reason` | "Obsolete" badge |

`score` is a similarity score 0-100, **not a probability**: show it as a score (e.g. a gauge),
never as "93 % sure". `decision_reasons[]` (`code` + `message`, `warning: true` on a reason
that did not block the status but deserves a look) explains the status:
`score_above_auto`, `clear_gap`, `single_candidate`, `close_runner_up` (warning: identical
candidate, score ≥ 99, associated automatically although the second one is close),
`ambiguous_gap`, `tie_broken_by_features` (the second candidate is close but differs on a
characteristic where the best one agrees with the product), `review_band`, `score_below_review`, `no_compatible_candidate`,
`feature_conflict`, `dimension_mismatch`, `dimensions_not_comparable`,
`previously_validated`, `previous_association_changed`. A candidate whose dimensions differ
(beyond rounding) is another product: it is excluded with a `dimension_mismatch` exclusion.
`deprecated_reason`: `product_changed`, `antalis_product_changed`, `antalis_product_missing`,
`antalis_product_deleted`, `reset_requested`. `outdated_config=true`: computed with an older
configuration (the next run refreshes it).

**Launching**

* `GET /matching/summary` → one entry per competitor (Antalis excluded): `availability`
  (`allowed`, `reason`, `message`: disable the button with the reason), `counts` per status,
  `eligible_products`, `never_matched`, `needs_review`, `deprecated`, `embedding_tokens`,
  the active `job` and `last_job`.
* `POST /matching/competitors/{key}/run` with `{"mode": "incremental"}` (default: only what
  changed: new products, deprecated matches, results computed with another config or
  Antalis catalog state), `"deprecated"` (only the obsolete ones) or `"all"` (every engine
  result) → `202` + a job, followed like any job (`GET /jobs/{id}` or
  `GET /competitors/{key}/worker`; `task: "matching"`). Human decisions are never
  recomputed unless deprecated. Embeddings are cached per text for every competitor: any
  mode only embeds texts never seen before (a rerun of `"all"` after a config change embeds
  nothing); `"reembed": true` forces every text of the run to be embedded again (paid,
  normally never needed). `job.estimate` / `POST .../worker/estimate` give the figures.
* `POST /matching/deprecated/rerun` (`{}` or `{"competitor": "packdiscount_fr"}`) → one
  `mode=deprecated` job per competitor having deprecated matches:
  `{"jobs": [...], "refused": [{competitor_key, code, message}], "nothing_to_do": [...]}`.

**Lists** (paginated, `limit`/`offset`):

* `GET /matching/matches` – everything. Filters: `competitor`, `status` (repeatable), `q`
  (words in the competitor product title/reference/brand), `antalis_q` (words in the
  associated or proposed Antalis product), `antalis_product_id` (all competitor products
  associated with / proposed for one Antalis product: price comparison), `min_score`,
  `max_score`, `decided` (human decision), `manual_choice`, `reason` (decision reason code,
  repeatable), `deprecated_reason`, `dimensions_compared`, `product_status`. Sort: `score`,
  `score_gap`, `updated_at` (default), `computed_at`, `decided_at`, `deprecated_at`,
  `title`, `id`; `order=asc|desc`.
* `GET /matching/review` – the review queue (`needs_review`, best scores first; same filters).
* `GET /matching/deprecated` – obsolete matches (newest first; `deprecated_reason` filter).
* `GET /matching/history` – every event (`computed`, `recomputed`, `validated`, `rejected`,
  `deprecated`, `reset`) with `data` = snapshot of the previous state; filters
  `competitor`, `product_id`, `event`, `job_id`, `actor`.

Each list item: `id`, `status`, `product` / `antalis_product` / `proposed_antalis_product`
(`{id, competitor_key, catalog_reference, title, url, brand, category, status,
normalized_attributes, image_url}`, the same product brief as in candidates and
`rejected_antalis_products`; `image_url` = first product image or null), `score`, `runner_up_score`, `score_gap`, `dimensions_compared`,
`decision_reasons`, decision and deprecation fields, `computed_at`, `job_id`, `revision`.

**Review screen** – `GET /matching/products/{product_id}` = the list item plus:

* `analysis`: what the engine read of the competitor product (`title`, `description_used`,
  `category`, `dimensions` with value/unit/source, `product_type`, `features`);
* `candidates[]` (ranked, then the best excluded ones with `rank: null`): `antalis_product`,
  `score`, `semantic_score` / `lexical_score` / `dimension_score` (0..1, null = not
  comparable), `weights` applied, `semantic.cosine`, `lexical.shared_terms`,
  `dimensions.measures[]` (`label`, `competitor`, `reference`, `unit`,
  `relative_difference`, `score`), `features[]` (`product_type`, colour, flute...:
  `match`/`conflict`/`unknown`), `differences[]`, `exclusions[]` (why it can never be
  associated), `review_flags[]` (why it cannot be automatic), `retrieved_by`, `is_proposed`,
  `is_associated`, `rejected_by_human`;
* `rejected_antalis_products`, `history[]` (newest first).

A good layout: the competitor product on the left, the candidates as rows with the final
score, the three sub-scores and their weights, the compared measures side by side
(highlight `differences`), and the exclusions/flags as warnings.

**Decisions** (each returns the updated detail; `decided_by` is free text for the history):

* `POST /matching/products/{id}/validate` `{}` → confirms the proposal;
  `{"antalis_product_id": 123, "decided_by": "alice", "comment": "..."}` → associates
  another Antalis product (search it with `GET /products?competitor=antalis_fr&q=...`;
  check it first with `GET /matching/products/{id}/compare/{antalis_product_id}`, same
  candidate structure, `semantic_available=false` when an embedding is missing).
* `POST /matching/products/{id}/reject` `{"comment": "..."}` → `rejected` (no equivalent);
  the proposal is remembered and never proposed again.
* `POST /matching/products/{id}/reset` `{"clear_rejections": false}` → back to the engine
  (`deprecated` / `reset_requested`, recomputed by the next run).

A validated/rejected match stays as decided across reruns until the competitor product or
the associated Antalis product changes: it then becomes `deprecated` (former association
kept, `matches_deprecated` notification). Obsolescence is detected after every catalog sync
/ price refresh, at the start of every matching run and after a product edit through the API.

## MCP server (AI agents)

`POST /api/v1/mcp?api_key=<key>` is an [MCP](https://modelcontextprotocol.io) server
(Streamable HTTP transport, stateless, JSON responses) whose tools are **every endpoint of
this API** but the event stream (`GET /events`): an agent (Claude Code, Claude Desktop, ...)
can list and call them directly.

* Add it to a client with the URL only, e.g.
  `claude mcp add --transport http catalog "https://<host>/api/v1/mcp?api_key=<key>"`.
  The `X-API-Key` header works too, for clients that can send headers.
* Tools are generated from `openapi.json` at startup: one tool per endpoint, named after the
  route function (`list_products`, `start_worker`, `validate`...). The description starts
  with the method and path (`POST /api/v1/competitors/{key}/worker/start: ...`); path and query
  parameters are top-level arguments, the JSON body goes in `body`.
* Each tool carries the MCP behaviour hints, derived from the HTTP method and success status:
  GET is read-only; a POST answered 201 (creation) is additive; PATCH, DELETE and the other
  POSTs (actions: start, cancel, validate...) are destructive; GET, PATCH and DELETE are
  idempotent, POST never. `openWorldHint` is false: a call only touches the API's database.
* A call is replayed in-process against the API itself with the same key: same validation,
  same errors. The result is the endpoint's JSON response, or `HTTP <status>: <error body>`
  with `isError: true`.
* A new endpoint becomes a tool with nothing to add on the MCP side.
* The key in the URL is masked (`api_key=***`) in the server logs.

## Endpoint index

All paths are relative to `/api/v1`. Request/response details: `openapi.json`.

| Method | Path | Purpose |
|---|---|---|
| POST | `/mcp?api_key=<key>` | MCP server: every endpoint below as a tool (not in `openapi.json`) |
| GET | `/health` | API, database and worker liveness (no auth) |
| GET | `/stats` | global counters |
| GET | `/stats/overview` | daily activity, period totals, Scrape.do credits, price position (`days`, `tz`) |
| GET | `/events` | live console events (Server-Sent Events, not an MCP tool) |
| GET | `/scrapedo/account` | Scrape.do plan and remaining credits (max 10 calls/min) |
| GET | `/competitors` | competitors with stats and worker state |
| GET | `/competitors/{key}` | + config snapshot and task estimates |
| GET | `/competitors/{key}/worker` | worker state, active job with progress, last job, allowed tasks |
| POST | `/competitors/{key}/worker/start` | start a task (`{"task", "options"}`) |
| POST | `/competitors/{key}/worker/pause` | pause the running job |
| POST | `/competitors/{key}/worker/resume` | resume the paused job |
| POST | `/competitors/{key}/worker/stop` | cancel the active job |
| POST | `/competitors/{key}/worker/estimate` | estimate a task without starting it |
| GET | `/jobs` | job history (`competitor`, `task`, `status`, `active`) |
| GET | `/jobs/{id}` | one job |
| POST | `/jobs/{id}/cancel`, `/jobs/{id}/pause`, `/jobs/{id}/resume` | same actions by job id |
| POST | `/jobs/{id}/restart` | restart an interrupted/failed/cancelled job, skipping the work done |
| DELETE | `/jobs/{id}` | delete a finished job |
| GET/POST | `/categories` | list/search (`competitor`, `parent_id`, `roots`, `status`, `kind`, `q`) / create |
| GET | `/categories/tree` | nested tree (`competitor` required) |
| GET/PATCH/DELETE | `/categories/{id}` | one category (with `path`, counts) / update / delete |
| POST | `/categories/{id}/ban` | ban: delete it with its subtree, skip it in every crawl |
| POST | `/categories/{id}/scrape` | catalog sync of this category only |
| POST | `/categories/{id}/match` | matching of this category's products only |
| GET | `/categories/banned` | banned categories (`competitor`, `q`) |
| GET | `/categories/banned/{ban_id}` | one banned category |
| POST | `/categories/banned/{ban_id}/unban` | recreate it empty (`{"scrape": true}`: and queue its sync) |
| GET/POST | `/products` | search / create |
| GET | `/products/facets` | filter values with counts |
| GET | `/products/price-series` | price history of 1 to 25 products in one call (`ids=12,40,7`), one series per product in `ids` order: lowest price per capture time |
| GET | `/products/by-reference/{competitor}/{reference}` | lookup by reference |
| GET/PATCH/DELETE | `/products/{id}` | detail / update / delete (with its prices) |
| GET | `/products/{id}/prices` | latest capture (all tiers) |
| GET | `/products/{id}/prices/history` | all observations, oldest first |
| GET | `/products/{id}/prices/for-quantity` | applicable latest tier for `quantity` |
| GET/POST | `/observations` | list (`product_id`, `competitor`, `run_id`, `capture_id`, `since`, `until`) / add a manual price |
| GET/PATCH/DELETE | `/observations/{id}` | one observation |
| GET | `/runs` | runs (`competitor`, `operation`, `status`, `full_scope`) |
| GET/DELETE | `/runs/{id}` | run detail with `item_counts` and `stats` / delete |
| GET | `/runs/{id}/items` | page outcomes of a run (`status`, `item_type`) |
| POST | `/runs/{id}/retry-failed` | queue a job refetching only the failed pages of the run |
| GET | `/run-items` | page outcomes across runs (`competitor`, `status`, `item_type`, `product_id`, `url`) |
| GET | `/matching/config` | thresholds, weights, model, whole matching config, `configured` |
| GET | `/matching/summary` | matching state per competitor (`competitor`) |
| POST | `/matching/competitors/{key}/run` | start a matching job (`{"mode", "reembed"}`) |
| POST | `/matching/deprecated/rerun` | recompute the deprecated matches (`{"competitor"}` optional) |
| GET | `/matching/matches` | all matches (filters, sort) |
| GET | `/matching/review` | review queue (`needs_review`) |
| GET | `/matching/deprecated` | obsolete matches |
| GET | `/matching/history` | events of all matches |
| GET | `/matching/products/{product_id}` | one match: analysis, candidates with score breakdown, history |
| GET | `/matching/products/{product_id}/compare/{antalis_product_id}` | score breakdown against any Antalis product |
| POST | `/matching/products/{product_id}/validate` | validate the proposal / associate another product |
| POST | `/matching/products/{product_id}/reject` | no equivalent |
| POST | `/matching/products/{product_id}/reset` | recompute by the engine |
| GET | `/notifications` | list (`unread`, `level`, `kind`, `competitor`, `job_id`, `since_id`) |
| GET | `/notifications/unread-count` | unread badge |
| POST | `/notifications/read-all` | mark all (filtered) as read |
| GET/DELETE | `/notifications/{id}` | one notification |
| POST | `/notifications/{id}/read`, `/notifications/{id}/unread` | toggle read state |

## Start options (body of `worker/start` and `worker/estimate`)

`catalog_sync` (all optional; leave empty for the normal full sync):

| option | default | effect |
|---|---|---|
| `resume_within_hours` | 48 | products synced less than N h ago are confirmed without refetch (0 = refetch all) |
| `root_urls` | config | crawl only from these URLs (partial scope) |
| `max_listing_pages` / `max_products` | none | stop after N listing pages / N product pages (partial scope, for tests). `max_products` counts pages: a page holding several variants counts once |
| `skip_products` | false | only crawl categories and product links |
| `allow_mass_missing` / `max_missing_ratio` | false / 0.2 | safety threshold for flagging products missing |
| `retry_failed_run_id` | none | only the pages that failed in that catalog run (partial scope); `POST /runs/{id}/retry-failed` sets it for you |
| `category_id` | none | only this category and its subtree (partial scope); `POST /categories/{id}/scrape` sets it for you |

A catalog sync with partial-scope options never updates `last_full_catalog_at` and never
flags anything missing.

`price_refresh` (all optional; empty = every active product):

| option | effect |
|---|---|
| `category` | category id, external id or URL: whole subtree |
| `references` | list of catalog references |
| `retry_failed_run_id` | only the products that failed in that run |
| `skip_fresh_hours` | skip products priced less than N h ago |
| `include_missing` | also refresh products flagged missing |
| `include_failed` | `false`: leave out the products whose latest API answer was an error or had no price (`api_price_refresh` only) |
| `update_details` | default `true`: also re-parse descriptions/characteristics/images from the same page (no extra request); `false` = prices only |
| `limit` | at most N products (not pages: a page shared by several of them is fetched once) |

`matching`: `mode` = `incremental` (default) | `deprecated` | `all`, `reembed` = `false`
(default: cached embeddings reused) | `true` (see [Product matching](#product-matching)),
`category_id` = only the products of this category and its sub-categories.

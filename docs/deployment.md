# Deployment

The scraper and its console run as **one Coolify resource** built from
`docker-compose.coolify.yml` at the repository root: one push, one deployment. The shop is a
Shopify store, hosted by Shopify: the worker keeps it up to date through its Admin API.

```mermaid
flowchart LR
  user((You)) -->|HTTPS| console
  mcp((API / MCP clients)) -.->|HTTPS, X-API-Key| api
  subgraph Coolify resource
    console[console<br/>Next.js :3000] -->|http://api:8000| api[api<br/>FastAPI :8000]
    api --> db[(db<br/>PostgreSQL)]
    worker[worker<br/>jobs + schedules] --> db
  end
  worker -->|Scrape.do| sites((Competitor sites))
  worker -->|Admin API| shopify[(Shopify store)]
  customers((Customers)) -->|HTTPS| shopify
```

| service | role | public domain |
|---|---|---|
| `console` | the dashboard: planning, pricing, jobs, matching... (password login) | yes |
| `api` | the scraper API (the console uses it internally; public for API/MCP clients) | yes (optional) |
| `worker` | runs the jobs and the recurring schedules | no |
| `db` | PostgreSQL 16 of the scraper | no |

## First deployment

1. **Server**: Coolify v4 with Docker Engine ≥ 25; about 1 GB of RAM for the running stack.
2. Coolify > **New resource** > this Git repository > build pack **Docker Compose**, base
   directory `/`, compose file `docker-compose.coolify.yml`, branch `main`.
3. **Environment variables** (Coolify generates every `SERVICE_PASSWORD_*` and `SERVICE_URL_*`):

   | variable | |
   |---|---|
   | `API_KEY` | required: `python -c "import secrets; print(secrets.token_urlsafe(32))"` |
   | `SCRAPEDO_API_KEY` | required: scraping |
   | `VOYAGE_API_KEY` | product matching (without it, matching is disabled) |
   | `ANTALIS_API_USER`, `ANTALIS_API_PASSWORD` | Antalis customer prices and availability (task `api_price_refresh`) |
   | `TYPESAFE_API_KEY` | AI review of the matches (task `ai_review`) |
   | `SHOPIFY_STORE` + `SHOPIFY_ACCESS_TOKEN` (or `SHOPIFY_CLIENT_ID`, `SHOPIFY_CLIENT_SECRET`) | the shop: [shop.md](shop.md#setting-up-the-store) |
   | `SHOP_PUBLIC_URL` | the storefront, linked from the console |
   | `CORS_ORIGINS` | only if a browser application must call the public API |

4. **Domains**: Coolify proposes one for `console` (port 3000) and `api` (8000). Use your own
   domain for the console, and switch them to `https://`.
5. **Deploy**, then log in to the console with the password `SERVICE_PASSWORD_DASHBOARD`
   (Coolify > the resource > Environment variables; change it there if you prefer your own).

## Getting the system running

1. **Console > Competitors > Antalis France**: run a **catalog sync** (the reference catalog), then
   the competitors' catalog syncs.
2. **Matching**: run it per competitor and review the proposals.
3. **Antalis page > Send to the shop**: paste the references to sell. New products are drafts
   in Shopify; activate them in its admin, or with the "publish" option (a product without price
   is never published).
4. **Pricing**: choose the rule or write the formula, check the preview, **Save**, then **Send
   prices to the shop**.
5. **Planning**: the recurring jobs, e.g. a price refresh of each competitor every night, the
   Antalis API (customer prices and availability) after it, then **Shop prices** and **Shop
   stock** in the morning. Scraping costs Scrape.do credits: start with a weekly refresh and
   tighten it if needed.

## Updates

Push to `main`, then redeploy (or enable the Coolify webhook). The scraper migrates its database
by itself at start-up. Running jobs stop after their current page and are resumed by the new
worker (`WORKER_AUTO_RESUME`). Rules for migrations (stay compatible with the previous release
during the deploy overlap): [scraper.md](scraper.md#server-deployment-coolify).

## Backups

The scraper database lives in the `pgdata` volume. Schedule backups in Coolify (resource > the
`db` service > Backups, to S3) or dump it from a terminal of the server:

```bash
docker exec <db container> pg_dump -U scraper -Fc competitor_catalog > scraper.dump
```

The shop's data is kept by Shopify.

## Health

| check | URL |
|---|---|
| API, database, worker | `GET https://<api domain>/api/v1/health` (503 when the database is down; `worker.online`) |
| console | `GET https://<console domain>/healthz` |
| shop | `uv run catalog-scraper shop-check` (credentials and permissions of the Shopify app) |

The console's overview page shows the worker, the running jobs and the recurring jobs.

## Coolify notes

* `SERVICE_URL_<NAME>_<PORT>` routes the domain to that container port, and its value keeps the
  port: the public URL is `SERVICE_URL_<NAME>`.
* Coolify generates the domains in `http://` on the first deployment of the file: switch them to
  `https://` (resource > the service > Domains) and redeploy.

## History

* 2026-12-08: the scraper resource (`box-scraping`, which already used this file with the same
  `db`, `api`, `worker` and `pgdata` names) was redeployed with the console and a Shopware shop;
  its database was kept, the console reuses the old dashboard password, and the separate
  `scraping-frontend` project was deleted.
* 2026-12-09: the shop moved to Shopify; the Shopware services (`shop*`) and their volumes left
  the file. After the redeploy, delete the orphan containers and volumes `shop-db-data`,
  `shop-files`, `shop-media`, `shop-thumbnail`, `shop-theme`, `shop-sitemap` from the server
  (Coolify does not remove them), and the variables `SERVICE_PASSWORD_MARIADB*`,
  `SERVICE_PASSWORD_SHOPADMIN`, `SERVICE_PASSWORD_64_APPSECRET`, `SERVICE_URL_SHOP*`, `MAILER_DSN`.

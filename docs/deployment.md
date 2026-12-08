# Deployment

The whole project runs as **one Coolify resource** built from `docker-compose.coolify.yml` at the
repository root: one push, one deployment, the three parts wired together on the internal
network.

```mermaid
flowchart LR
  user((You)) -->|HTTPS| console
  customers((Customers)) -->|HTTPS| shop
  mcp((API / MCP clients)) -.->|HTTPS, X-API-Key| api
  subgraph Coolify resource
    console[console<br/>Next.js :3000] -->|http://api:8000| api[api<br/>FastAPI :8000]
    api --> db[(db<br/>PostgreSQL)]
    worker[worker<br/>jobs + schedules] --> db
    worker -->|http://shop:8000<br/>admin login| shop[shop<br/>Shopware :8000]
    shop --> shopdb[(shop-db<br/>MariaDB)]
    shopworker[shop-worker / shop-scheduler] --> shopdb
  end
  worker -->|Scrape.do| sites((Competitor sites))
```

| service | role | public domain |
|---|---|---|
| `console` | the dashboard: planning, pricing, jobs, matching... (password login) | yes |
| `api` | the scraper API (the console uses it internally; public for API/MCP clients) | yes (optional) |
| `worker` | runs the jobs and the recurring schedules | no |
| `db` | PostgreSQL 16 of the scraper | no |
| `shop` | Shopware storefront and administration (`/admin`) | yes |
| `shop-worker`, `shop-scheduler` | Shopware message queue and scheduled tasks | no |
| `shop-init` | installs Shopware on the first deployment, migrates it on the next ones, then exits | no |
| `shop-db` | MariaDB of the shop | no |

## First deployment

1. **Server**: Coolify v4 with Docker Engine ≥ 25. Shopware and two databases need memory: plan for
   about 4 GB of RAM for the running stack, more while the shop image builds (its storefront and
   administration assets are compiled during the build).
2. Coolify > **New resource** > this Git repository > build pack **Docker Compose**, base
   directory `/`, compose file `docker-compose.coolify.yml`, branch `main`.
3. **Environment variables** (Coolify generates every `SERVICE_PASSWORD_*` and `SERVICE_URL_*`):

   | variable | |
   |---|---|
   | `API_KEY` | required: `python -c "import secrets; print(secrets.token_urlsafe(32))"` |
   | `SCRAPEDO_API_KEY` | required: scraping |
   | `VOYAGE_API_KEY` | product matching (without it, matching is disabled) |
   | `ANTALIS_API_USER`, `ANTALIS_API_PASSWORD` | Antalis customer prices (task `api_price_refresh`) |
   | `TYPESAFE_API_KEY` | AI review of the matches (task `ai_review`) |
   | `MAILER_DSN` | emails of the shop, e.g. `smtp://user:password@smtp.example.com:587` |
   | `CORS_ORIGINS` | only if a browser application must call the public API |

4. **Domains**: Coolify proposes one for `console` (port 3000), `api` (8000) and `shop` (8000).
   Use your own domains for the console and the shop, and switch them to `https://`.
5. **Deploy**. The first start of the shop installs Shopware (French, EUR): `shop` becomes healthy
   after `shop-init` exits, a few minutes later.
6. **Logins** (Coolify > the resource > Environment variables):
   * console: the password `SERVICE_PASSWORD_DASHBOARD` (change it there if you prefer your own);
   * shop administration (`https://<shop domain>/admin`): `admin` / `SERVICE_PASSWORD_SHOPADMIN`.

## Getting the system running

1. **Console > Competitors > Antalis France**: run a **catalog sync** (the reference catalog), then
   the competitors' catalog syncs.
2. **Matching**: run it per competitor and review the proposals.
3. **Antalis page > Send to the shop**: paste the references to sell. New products are created
   inactive; publish them in the shop administration or with the "activate" option (a product
   without price is never published).
4. **Pricing**: choose the rule or write the formula, check the preview, **Save**, then **Send
   prices to the shop**.
5. **Planning**: the recurring jobs, e.g. a price refresh of each competitor every night, the
   Antalis customer prices after it, then **Shop prices** in the morning. Scraping costs Scrape.do
   credits: start with a weekly refresh and tighten it if needed.
6. **Shop administration**: company and legal pages, payment plugin, shipping, invoices (checklist
   in [shop/README.md](../shop/README.md#before-opening-the-shop-admin-no-code)).

## Updates

Push to `main`, then redeploy (or enable the Coolify webhook). The scraper and the shop migrate
their databases by themselves at start-up. Running jobs stop after their current page and are
resumed by the new worker (`WORKER_AUTO_RESUME`). Rules for scraper migrations (stay compatible
with the previous release during the deploy overlap): [scraper.md](scraper.md#server-deployment-coolify).

## Backups

Everything that cannot be rebuilt lives in volumes: `pgdata` (scraper database), `shop-db-data`
(shop database), `shop-media`, `shop-files`, `shop-thumbnail`, `shop-theme`, `shop-sitemap`.

* Databases: schedule backups in Coolify (resource > the database service > Backups, to S3) or
  dump them from a terminal of the server:

  ```bash
  docker exec <db container> pg_dump -U scraper -Fc competitor_catalog > scraper.dump
  docker exec <shop-db container> sh -c 'mariadb-dump -u root -p"$MARIADB_ROOT_PASSWORD" shopware' > shop.sql
  ```

* Shop media: copy the `shop-media` and `shop-files` volumes with the server backup.
* Never change `SERVICE_PASSWORD_64_APPSECRET` once the shop runs (it signs the shop's logins).

## Health

| check | URL |
|---|---|
| API, database, worker | `GET https://<api domain>/api/v1/health` (503 when the database is down; `worker.online`) |
| console | `GET https://<console domain>/healthz` |
| shop | the storefront answers; Coolify shows the containers' health |

The console's overview page shows the worker, the running jobs and the recurring jobs.

## Coolify notes

* `SERVICE_URL_<NAME>_<PORT>` routes the domain to that container port, and its value keeps the
  port (`https://shop-...:8000`): the public URL is `SERVICE_URL_<NAME>` (used for `APP_URL`).
* Coolify generates the console and shop domains in `http://` on the first deployment of the
  file: switch them to `https://` (resource > the service > Domains) and redeploy.
* Coolify shows the logs of a one-shot service (`shop-init`) only in its UI (resource > the
  service > Logs), not in the deployment log nor through its API.

## History

On 2026-12-08 the scraper resource (`box-scraping`, which already used this file with the same
`db`, `api`, `worker` and `pgdata` names) was redeployed with the console and the shop: its
database was kept, the console reuses the old dashboard password (`SERVICE_PASSWORD_DASHBOARD`),
and the separate `scraping-frontend` project was deleted.

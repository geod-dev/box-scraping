# Packaging shop: competitor scraper, console and Shopify store

An e-shop of packaging products (sourced from Antalis) whose prices follow the competitors:

1. the **scraper** crawls the catalogs and prices of Antalis and of its competitors (Packdiscount,
   Cenpac, carton.fr), and matches every competitor product with the Antalis product it
   corresponds to;
2. the **console** is where you plan the recurring jobs, review the matches, define the pricing
   rule or formula, and send products, prices and stock to the shop;
3. the **shop** is a Shopify store that sells the products (catalog, cart, checkout, customer
   accounts); the worker keeps it up to date through its Admin API ([docs/shop.md](docs/shop.md)).

```mermaid
flowchart LR
  sites((Antalis and<br/>competitor sites)) -->|scraping| worker
  subgraph scraper [scraper - Python]
    api[API] --- db[(PostgreSQL)]
    worker[worker:<br/>jobs + schedules] --- db
  end
  console[console - Next.js] -->|server side| api
  worker -->|products, prices, stock| shop[(Shopify store)]
```

## Repository

| folder | part | stack | docs |
|---|---|---|---|
| `/` (`src/`, `config/`, `migrations/`, `tests/`) | scraper: API + worker | Python 3.12, FastAPI, SQLAlchemy, PostgreSQL | [docs/scraper.md](docs/scraper.md), [API guide](docs/api/README.md) |
| [`frontend/`](frontend/) | console (dashboard) | Next.js 16, React 19, shadcn/ui | [frontend/README.md](frontend/README.md) |
| `docs/` | reference: scraper, API, shop, deployment, observations of each competitor site | | [docs/shop.md](docs/shop.md) |
| `docker-compose.coolify.yml` | production: scraper and console as one Coolify resource | | [docs/deployment.md](docs/deployment.md) |
| `.github/workflows/ci.yml` | checks of each part (tests, lint, type check, image builds) | | |

## Local development

Requirements: Python ≥ 3.12 with [uv](https://docs.astral.sh/uv/), Node.js 22, Docker.

```bash
# scraper: database, migrations, API on :8000, worker
cp .env.example .env                    # set SCRAPEDO_API_KEY, API_KEY... (never commit .env)
docker compose up -d                    # PostgreSQL 16 on localhost:5433 (+ the test database)
uv sync
uv run catalog-scraper api              # http://localhost:8000/api/v1/docs
uv run catalog-scraper worker           # in another terminal

# console on :3000
cd frontend && cp .env.example .env.local   # SCRAPER_API_KEY = the API_KEY above
npm install && npm run dev
```

The shop tasks need a Shopify store (a development store is free): set `SHOPIFY_*` in `.env`
and check with `uv run catalog-scraper shop-check` ([docs/shop.md](docs/shop.md)). Scraping costs
Scrape.do credits and local data is thrown away: scrape a few pages only when a test needs it.

## Checks

```bash
uv run ruff check src tests && uv run ruff format --check src tests && uv run pytest
cd frontend && npm run lint && npx tsc --noEmit && npm run build
```

CI runs the same checks on every push, plus the Docker builds and an up-to-date check of
`docs/api/openapi.json` (regenerate it with `uv run catalog-scraper export-openapi`, then copy it
to `frontend/docs/openapi.json`).

## Deployment

One Coolify resource for the scraper and the console: [docs/deployment.md](docs/deployment.md).

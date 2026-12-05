# Shop (Shopware 6)

The e-shop of the project: **Shopware 6.7 Community Edition** (open source, self-hosted).
Created on 2026-12-06 with the official tooling (`ghcr.io/shopware/docker-dev` →
`new-shopware-setup`, then `composer require shopware/deployment-helper`).

It is fed by the scraper (root of the repository): **operation D** (`catalog-scraper shop-export`,
or **Send to the shop** in the dashboard) creates and updates the products from the scraped
Antalis data. See "Operation D" in the root README.

What Shopware brings out of the box: cart, checkout, customer accounts, order emails, PDF
invoices / delivery notes / credit notes, categories with filters, search, legal pages
(terms, privacy, imprint, withdrawal) with the terms checkbox at checkout, cookie consent
manager, Google Analytics integration, tiered prices, net prices for business customer groups,
minimum quantity / quantity step per product, French translations.

## Files

| file | what |
|---|---|
| `composer.json`, `composer.lock`, `symfony.lock`, `config/`, `src/`, `custom/` | the Shopware project (dependencies in `vendor/`, not committed) |
| `.env` | defaults (committed, no production secret); local overrides in `.env.local` (not committed) |
| `compose.yaml`, `compose.override.yaml`, `Makefile` | **development** stack of the official tooling (code mounted from this folder) |
| `Dockerfile`, `.dockerignore` | **production** image (official recipe: `shopware-cli project ci` + `ghcr.io/shopware/docker-base` FrankenPHP) |
| `docker-compose.coolify.yml` | **production** stack for Coolify: MariaDB, `init` (install/update), `web`, `worker`, `scheduler` |
| `.shopware-project.yml` | Deployment Helper hooks (French translations at first install) |
| `config/packages/shopware.yaml` | admin worker off in production (`SHOPWARE_ADMIN_WORKER=0`: the worker service does it) |

## Run it locally

**Like production** (recommended on Windows: no bind mount, fast), on <http://localhost:8010>:

```bash
cd shop
# a local copy without the Coolify-only key, and a port for the web service
sed '/exclude_from_hc/d' docker-compose.coolify.yml > /tmp/shop-local.yml
cat > /tmp/shop-local.env <<'EOF'
SHOP_URL=http://localhost:8010
SERVICE_PASSWORD_64_APPSECRET=change-me-local-secret-of-at-least-32-characters
SERVICE_PASSWORD_MARIADB=shopware
SERVICE_PASSWORD_MARIADBROOT=root
SERVICE_PASSWORD_SHOPADMIN=shopware
EOF
printf 'services:\n  web:\n    ports: ["8010:8000"]\n' > /tmp/shop-ports.yml
docker compose -p shoplocal --project-directory . --env-file /tmp/shop-local.env \
  -f /tmp/shop-local.yml -f /tmp/shop-ports.yml up -d --build
```

The first start installs Shopware (French, EUR) and takes ~2 minutes (`docker logs -f shoplocal-init-1`).
Admin: <http://localhost:8010/admin>, `admin` / `shopware`.

**Development stack** (to change templates, themes, plugins; slow on Windows because the code is
mounted from this folder):

```bash
docker compose up -d                                   # or: make up
docker compose exec web composer install
docker compose exec web bin/console system:install --basic-setup --create-database --drop-database --force
docker compose exec web bin/console translation:install --locales fr-FR
```

Storefront <http://localhost:8000>, admin <http://localhost:8000/admin> (`admin` / `shopware`),
emails in Mailpit (port shown by `docker compose ps`), database in Adminer (<http://localhost:9080>).

## Connect the scraper

1. Shop admin > Settings > System > **Integrations** > Add integration, role *Administrator*:
   copy the access key id and the secret.
2. Scraper environment (`.env` locally, Coolify for the worker and the API): `SHOPWARE_URL` (the
   shop URL), `SHOPWARE_CLIENT_ID` (access key id), `SHOPWARE_CLIENT_SECRET` (secret).
3. `uv run catalog-scraper shop-setup` (French VAT, French storefront texts, custom fields, cart
   quantity limit), then `uv run catalog-scraper shop-export 503623`.

## Deploy on Coolify

New resource > Docker Compose, this repository, base directory `/shop`, compose file
`docker-compose.coolify.yml`. Give the `web` service its domain (port 8000) and set `SHOP_URL` to
that `https://` URL; Coolify generates the `SERVICE_PASSWORD_*` values (admin login:
`admin` / `SERVICE_PASSWORD_SHOPADMIN`). `APP_SECRET` signs the API logins: never change it once
the shop runs. Set `MAILER_DSN` (SMTP of your mail provider) for the shop to send emails.
Media (`public/media`, thumbnails, theme, sitemap, `files`) live in volumes: back them up with
the database.

## Before opening the shop (admin, no code)

* **Company and legal**: Settings > Basic information: company, address, VAT number, contact, and
  the *shop pages* (terms/CGV, privacy, imprint/mentions légales, withdrawal) linked to the
  storefront footer and the checkout. Write their content under Content > Shopping Experiences.
* **Business customers**: Settings > Customer groups: a "Professionnels" group with *net prices*
  display and company registration (company name, VAT id); the storefront shows prices excl. VAT
  to them.
* **Payments**: Extensions > Store: PayPal, Mollie or Stripe (free official plugins).
* **Emails**: `MAILER_DSN` (or Settings > Mailer), then check the templates under Settings > Email templates.
* **Cookie consent and analytics**: the consent banner is built in and shown by default; Google
  Analytics is set per sales channel (Sales channels > Storefront, Google Analytics tab) and only
  runs after the visitor's consent.
* **Invoices**: Settings > Documents (number ranges, logo, legal mentions).
* **Shipping**: Settings > Shipping (rules per weight: the export fills the product weights).

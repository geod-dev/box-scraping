# Shop (Shopware 6.7)

- Read `README.md` of this folder: files, local run, deployment, scraper connection.
- Products, categories, properties and manufacturers created by the scraper (operation D) have ids derived from the Antalis data (`competitor_catalog.shopware.stable_id`): change the export (`src/competitor_catalog/services/shop_export.py` at the repository root), not the shop data by hand, when a mapping is wrong.
- `vendor/` is not committed: `composer install` (dev stack) or the Docker build (`shopware-cli project ci`) installs it.
- Production runs from `docker-compose.coolify.yml` at the repository root (shop services `shop-*`); it uses Coolify-only keys (`exclude_from_hc`): remove them for a plain `docker compose` run (see README).

"""Command line entry point: ``catalog-scraper <command>`` (or ``python -m competitor_catalog``)."""

from __future__ import annotations

import argparse
import json
import os
import re
import sys
from decimal import Decimal
from pathlib import Path
from typing import Any

from sqlalchemy import func, select

from competitor_catalog.app import build_context, build_fetcher, build_matching_runtime, session_factory
from competitor_catalog.core.config import load_competitor_config, load_competitor_configs
from competitor_catalog.db import repositories as repo
from competitor_catalog.db.models import Category, Product, ScrapeRun, ScrapeRunItem
from competitor_catalog.db.session import transaction
from competitor_catalog.logging_setup import configure_logging, register_secret
from competitor_catalog.services.catalog_sync import CatalogSync, CatalogSyncOptions
from competitor_catalog.services.price_refresh import PriceRefresh, PriceRefreshOptions
from competitor_catalog.settings import PROJECT_ROOT, load_settings


def main(argv: list[str] | None = None) -> int:
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8")
    parser = _parser()
    args = parser.parse_args(argv)
    settings = load_settings()
    register_secret(settings.scrapedo_api_key)
    register_secret(settings.voyage_api_key)
    register_secret(os.environ.get("ANTALIS_API_PASSWORD"))
    register_secret(os.environ.get("TYPESAFE_API_KEY"))
    register_secret(os.environ.get("SHOPWARE_CLIENT_SECRET"))
    configure_logging(args.log_level or settings.log_level)
    return int(args.func(args, settings) or 0)


def _parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="catalog-scraper", description=__doc__)
    p.add_argument("--log-level", help="DEBUG, INFO, WARNING (default: LOG_LEVEL or INFO)")
    sub = p.add_subparsers(dest="command", required=True)

    s = sub.add_parser("db-upgrade", help="apply database migrations (alembic upgrade head)")
    s.set_defaults(func=cmd_db_upgrade)

    s = sub.add_parser("competitors", help="list configured competitors and sync them into the database")
    s.set_defaults(func=cmd_competitors)

    s = sub.add_parser("scrapedo-check", help="validate the Scrape.do integration (account info + 1 request)")
    s.add_argument("--competitor", default="antalis_fr")
    s.add_argument("--url", help="URL to fetch (default: first root URL of the competitor)")
    s.set_defaults(func=cmd_scrapedo_check)

    s = sub.add_parser(
        "antalis-api-check", help="ask the Antalis pricing API the price of a few products (nothing stored)"
    )
    s.add_argument(
        "reference",
        nargs="+",
        help="Antalis product number (e-shop SKU), optionally with its unit and quantity: 402704 or 402704:ZBX:1",
    )
    s.add_argument("--unit", default="", help="order unit of the lines without one (default: empty)")
    s.add_argument("--quantity", type=Decimal, default=Decimal(1), help="quantity of the lines without one")
    s.add_argument("--url", help="endpoint (default: ANTALIS_API_URL, else options.api_pricing.url of antalis_fr)")
    s.add_argument(
        "--delivery-date",
        help="requested delivery date YYYY-MM-DD, or 'none' (default: options.api_pricing.delivery_days)",
    )
    s.add_argument("--address", help="AntalisDeliveryAddressID (default: ANTALIS_API_DELIVERY_ADDRESS_ID, else empty)")
    s.add_argument(
        "--diagnose",
        action="store_true",
        help="ask the same lines several ways (date, delivery address, unit) and compare the answers",
    )
    s.add_argument("--raw", action="store_true", help="also print the raw SOAP request and answer")
    s.set_defaults(func=cmd_antalis_api_check)

    s = sub.add_parser("api-price-refresh", help="OPERATION C: store the customer prices of the pricing API")
    s.add_argument("--competitor", default="antalis_fr")
    s.add_argument("--category", help="category id, external id or URL (whole subtree)")
    s.add_argument("--product", action="append", default=[], help="catalog reference (repeatable)")
    s.add_argument("--skip-fresh-hours", type=float)
    s.add_argument("--include-missing", action="store_true")
    s.add_argument(
        "--exclude-failed",
        action="store_true",
        help="leave out the products whose latest API answer was an error or had no price",
    )
    s.add_argument("--limit", type=int)
    s.set_defaults(func=cmd_api_price_refresh)

    s = sub.add_parser(
        "shop-export", help="OPERATION D: export scraped products (images, texts, characteristics...) to the shop"
    )
    s.add_argument("reference", nargs="*", help="catalog reference (Antalis product number), e.g. 503623")
    s.add_argument("--competitor", default="antalis_fr")
    s.add_argument("--file", type=Path, help="file of references (one per line, or separated by commas/spaces)")
    s.add_argument("--category", help="category id, external id or URL (whole subtree)")
    s.add_argument("--limit", type=int)
    s.add_argument("--include-missing", action="store_true", help="also products no longer seen on the site")
    s.add_argument("--activate", action="store_true", help="publish the exported products that have a price")
    s.add_argument("--update-prices", action="store_true", help="also overwrite the price of products in the shop")
    s.set_defaults(func=cmd_shop_export)

    s = sub.add_parser("shop-check", help="check the connection to the shop (Shopify credentials and permissions)")
    s.set_defaults(func=cmd_shop_check)

    s = sub.add_parser("catalog-sync", help="OPERATION A: discover categories/products and sync details + prices")
    s.add_argument("--competitor", required=True)
    s.add_argument("--root-url", action="append", help="crawl only from this URL (repeatable; partial scope)")
    s.add_argument("--category", type=int, help="only this stored category (id) and its subtree (partial scope)")
    s.add_argument("--max-listing-pages", type=int, help="stop the listing crawl after N pages (partial scope)")
    s.add_argument(
        "--max-products",
        type=int,
        help=(
            "only sync the first N discovered product pages (partial scope; a page of several variants counts once; "
            "pages skipped by --resume-hours do not count)"
        ),
    )
    s.add_argument(
        "--skip-products",
        action="store_true",
        help=(
            "only crawl categories and product URLs; a product URL given as --root-url is still fetched once "
            "(to classify it) but not synced"
        ),
    )
    s.add_argument("--allow-mass-missing", action="store_true", help="bypass the missing-products safety threshold")
    s.add_argument(
        "--resume-hours", type=float, help="do not refetch products whose details were synced less than N hours ago"
    )
    s.add_argument("--request-interval", type=float, help="override the configured delay between requests (s)")
    s.set_defaults(func=cmd_catalog_sync)

    s = sub.add_parser("price-refresh", help="OPERATION B: refresh prices of already known products")
    s.add_argument("--competitor", required=True)
    s.add_argument("--category", help="category id, external id or URL (whole subtree)")
    s.add_argument("--product", action="append", default=[], help="catalog reference (repeatable)")
    s.add_argument("--retry-failed", type=int, metavar="RUN_ID", help="only products that failed in that run")
    s.add_argument("--skip-fresh-hours", type=float, help="skip products priced less than N hours ago")
    s.add_argument("--include-missing", action="store_true", help="also refresh products flagged missing")
    s.add_argument(
        "--update-details",
        action=argparse.BooleanOptionalAction,
        default=True,
        help="also re-parse description/characteristics/images from the same page (default; "
        "--no-update-details = prices only)",
    )
    s.add_argument("--limit", type=int)
    s.add_argument("--request-interval", type=float, help="override the configured delay between requests (s)")
    s.set_defaults(func=cmd_price_refresh)

    s = sub.add_parser("prices", help="show latest prices / history of a product")
    s.add_argument("--competitor", required=True)
    s.add_argument("--product", required=True, help="catalog reference")
    s.add_argument("--quantity", type=Decimal, help="quantity (in the tier quantity unit)")
    s.add_argument("--history", action="store_true", help="all observations instead of the latest capture")
    s.set_defaults(func=cmd_prices)

    s = sub.add_parser("product", help="show a stored product")
    s.add_argument("--competitor", required=True)
    s.add_argument("--product", required=True, help="catalog reference")
    s.set_defaults(func=cmd_product)

    s = sub.add_parser("categories", help="print the stored category tree")
    s.add_argument("--competitor", required=True)
    s.set_defaults(func=cmd_categories)

    s = sub.add_parser("runs", help="list recent runs, or show one run with --run")
    s.add_argument("--competitor")
    s.add_argument("--run", type=int)
    s.add_argument("--limit", type=int, default=15)
    s.set_defaults(func=cmd_runs)

    s = sub.add_parser("match", help="match a competitor's products with the reference catalog (Antalis)")
    s.add_argument("--competitor", required=True)
    s.add_argument("--mode", choices=["incremental", "deprecated", "all"], default="incremental")
    s.add_argument(
        "--reembed", action="store_true", help="embed the texts again even when cached (paid, normally never needed)"
    )
    s.add_argument("--category", type=int, help="only the products of this category (id) and its sub-categories")
    s.set_defaults(func=cmd_match)

    s = sub.add_parser("worker", help="run migrations, then execute the jobs requested through the API")
    s.add_argument("--once", action="store_true", help="one scheduling pass, wait for the started jobs, exit")
    s.set_defaults(func=cmd_worker)

    s = sub.add_parser("api", help="run migrations, then serve the HTTP API (uvicorn)")
    s.add_argument("--host", default=None, help="default: API_HOST or 0.0.0.0")
    s.add_argument("--port", type=int, default=None, help="default: API_PORT or 8000")
    s.set_defaults(func=cmd_api)

    s = sub.add_parser("export-openapi", help="write the OpenAPI schema (docs/api/openapi.json)")
    s.add_argument("--out", type=Path, default=PROJECT_ROOT / "docs" / "api" / "openapi.json")
    s.set_defaults(func=cmd_export_openapi)

    s = sub.add_parser("fetch", help="fetch one URL through Scrape.do and save the HTML (debug/fixtures)")
    s.add_argument("--competitor", required=True)
    s.add_argument("url")
    s.add_argument("--out", type=Path, required=True)
    s.set_defaults(func=cmd_fetch)
    return p


# --------------------------------------------------------------------------- commands


def cmd_db_upgrade(args: argparse.Namespace, settings: Any) -> int:
    from competitor_catalog.db.migrate import upgrade_database

    upgrade_database(settings.require_database_url())
    print("database schema up to date")
    return 0


def cmd_competitors(args: argparse.Namespace, settings: Any) -> int:
    configs = load_competitor_configs(settings.competitor_config_dir)
    factory = session_factory(settings)
    with transaction(factory) as session:
        for config in configs.values():
            competitor = repo.upsert_competitor(session, config)
            print(f"{competitor.id:>3}  {config.key:<20} {config.name:<25} enabled={config.enabled} {config.adapter}")
    return 0


def cmd_scrapedo_check(args: argparse.Namespace, settings: Any) -> int:
    config = load_competitor_config(settings.competitor_config_dir, args.competitor)
    with build_fetcher(settings, config, interval=0) as client:
        info = client.account_info()
        print(
            "account:",
            json.dumps(
                {
                    k: info.get(k)
                    for k in ("IsActive", "ConcurrentRequest", "RemainingMonthlyRequest", "MaxMonthlyRequest")
                }
            ),
        )
        url = args.url or config.root_urls[0]
        page = client.fetch(url)
        print(
            json.dumps(
                {
                    "url": url,
                    "status": page.status_code,
                    "final_url": page.final_url,
                    "bytes": len(page.text),
                    **{k: v for k, v in page.meta.items() if v is not None},
                },
                indent=2,
            )
        )
    return 0


def cmd_antalis_api_check(args: argparse.Namespace, settings: Any) -> int:
    import dataclasses
    from datetime import date

    import httpx

    from competitor_catalog.antalis_api import (
        AntalisApiCredentials,
        EnquiryLine,
        build_envelope,
        next_delivery_date,
        parse_response,
    )
    from competitor_catalog.services.api_price_refresh import pricing_config

    config = load_competitor_config(settings.competitor_config_dir, "antalis_fr")
    pricing = pricing_config(config)
    creds = AntalisApiCredentials.from_env(default_url=args.url or pricing.url)
    if creds is None:
        print("ANTALIS_API_USER / ANTALIS_API_PASSWORD are not set (see .env.example)")
        return 1
    if args.url:
        creds = dataclasses.replace(creds, url=args.url)
    if args.address is not None:
        creds = dataclasses.replace(creds, delivery_address_id=args.address.strip())
    if args.delivery_date and args.delivery_date.lower() == "none":
        delivery: date | None = None
    elif args.delivery_date:
        delivery = date.fromisoformat(args.delivery_date)
    else:
        delivery = next_delivery_date(pricing.delivery_days) if pricing.delivery_days is not None else None

    lines = []
    for ref in args.reference:
        product, _, rest = ref.partition(":")
        unit, _, quantity = rest.partition(":")
        lines.append(EnquiryLine(product.strip(), (unit or args.unit).strip(), Decimal(quantity or args.quantity)))
    print(f"user {creds.user}, customer {creds.customer_id}, endpoint {creds.url}")

    def ask(label: str, the_creds, the_lines, the_date) -> list | None:
        body = build_envelope(the_creds, the_lines, delivery_date=the_date)
        print(f"\n== {label}: address={the_creds.delivery_address_id or '-'} delivery_date={the_date or '-'}")
        if args.raw:
            print(body.decode())
        response = None
        for _attempt in range(3):  # the first connection of a process is sometimes dropped
            try:
                response = httpx.post(
                    the_creds.url,
                    content=body,
                    auth=(the_creds.user, the_creds.password),
                    headers={"Content-Type": "text/xml; charset=utf-8", "SOAPAction": '""'},
                    timeout=httpx.Timeout(120, connect=10),
                )
                break
            except httpx.HTTPError as exc:
                error = exc
        if response is None:
            print(f"no answer: {type(error).__name__}: {error or 'no detail'}")
            if isinstance(error, httpx.ConnectTimeout):
                print(
                    "the connection is not accepted: Antalis listens on ports 1000/1001, which many office"
                    " networks block; run this from the server"
                )
            return None
        print(f"HTTP {response.status_code}")
        if args.raw or response.status_code >= 400:
            print(response.text)
        if response.status_code >= 400 and b"Fault" not in response.content:
            return None
        result = parse_response(response.content)
        print(f"currency {result.currency}, header error {result.error_id}, header {result.raw_header}")
        for line in result.lines:
            price = f"{_n(line.unit_price)} / {_n(line.price_qty)} {line.price_unit}" if line.ok else "-"
            print(
                f"  {line.line_nr:>3} {line.product_id:<10} unit={line.order_unit or '':<4} qty={_n(line.quantity):<6} "
                f"price={price:<22} discount={_n(line.discount)}% available={line.available} "
                f"availability={line.availability or '-'} "
                f"error={line.error_id}{' (' + line.error_label + ')' if line.error_label else ''}"
            )
            if not line.ok:
                print(f"      raw: {line.raw}")
        return result.lines

    if not args.diagnose:
        return 0 if ask("enquiry", creds, lines, delivery) is not None else 2

    tomorrow = next_delivery_date(1)
    with_customer = dataclasses.replace(creds, delivery_address_id=creds.customer_id)
    variants = [
        ("as the task asks", creds, lines, delivery),
        ("no delivery date", creds, lines, None),
        ("delivery address = customer number", with_customer, lines, delivery or tomorrow),
        (
            f"unit {pricing.fallback_unit}, quantity 1",
            creds,
            [EnquiryLine(x.product_id, pricing.fallback_unit, Decimal(1)) for x in lines],
            delivery,
        ),
        ("unit ST, quantity 1", creds, [EnquiryLine(x.product_id, "ST", Decimal(1)) for x in lines], delivery),
    ]
    summary = []
    for label, the_creds, the_lines, the_date in variants:
        answered = ask(label, the_creds, the_lines, the_date)
        if answered is None:
            summary.append((label, "no answer"))
            continue
        priced = sum(1 for x in answered if x.ok)
        with_stock = sum(1 for x in answered if x.available)
        summary.append((label, f"{priced}/{len(the_lines)} priced, {with_stock} with availability"))
    print("\n== summary")
    for label, outcome in summary:
        print(f"  {label:<38} {outcome}")
    return 0


def cmd_api_price_refresh(args: argparse.Namespace, settings: Any) -> int:
    from competitor_catalog.services.api_price_refresh import (
        ApiPriceRefresh,
        ApiPriceRefreshOptions,
        make_client,
        pricing_config,
    )

    ctx = build_context(settings, args.competitor)
    pricing = pricing_config(ctx.config)
    if not pricing.enabled:
        print(f"{args.competitor} has no pricing API (options.api_pricing)")
        return 1
    options = ApiPriceRefreshOptions(
        category=args.category,
        references=args.product,
        skip_fresh_hours=args.skip_fresh_hours,
        include_missing=args.include_missing,
        include_failed=not args.exclude_failed,
        limit=args.limit,
    )
    client = make_client(pricing)
    try:
        result = ApiPriceRefresh(ctx.factory, ctx.competitor_id, client.enquire, pricing).run(options)
    finally:
        client.close()
    print(json.dumps({"status": result.status, "error": result.error, **result.counters}, indent=2))
    return 0 if result.status == "succeeded" else 2


def read_references(values: list[str], file: Path | None) -> list[str]:
    """References from the command line and/or a file: one per line, or separated by commas/spaces/semicolons."""
    text = " ".join(values)
    if file is not None:
        text += " " + file.read_text(encoding="utf-8")
    return list(dict.fromkeys(r for r in re.split(r"[\s,;]+", text) if r))


def cmd_shop_export(args: argparse.Namespace, settings: Any) -> int:
    from competitor_catalog.services.shop_export import ShopExport, ShopExportOptions
    from competitor_catalog.services.shop_tasks import connect
    from competitor_catalog.shop.config import shop_config

    ctx = build_context(settings, args.competitor)
    config = shop_config(ctx.config)
    if not config.enabled:
        print(f"{args.competitor} is not sold in the shop (options.shop_export)")
        return 1
    references = read_references(args.reference, args.file)
    if not references and not args.category and not args.limit:
        print("give references, --file, --category or --limit (refusing to export the whole catalog by accident)")
        return 1
    options = ShopExportOptions(
        references=references,
        category=args.category,
        limit=args.limit,
        include_missing=args.include_missing,
        activate=args.activate,
        update_prices=args.update_prices,
    )
    with connect(config) as shop:
        result = ShopExport(ctx.factory, ctx.competitor_id, shop, config).run(options)
    print(json.dumps({"status": result.status, "error": result.error, **result.counters}, indent=2, default=str))
    return 0 if result.status == "succeeded" else 2


def cmd_shop_check(args: argparse.Namespace, settings: Any) -> int:
    from competitor_catalog.services.shop_tasks import REFUSALS, connect
    from competitor_catalog.shop.config import ShopConfig
    from competitor_catalog.shop.shopify_client import ShopifyCredentials

    credentials = ShopifyCredentials.from_env()
    if credentials is None:
        print(REFUSALS["shop_export_not_configured"])
        return 1
    with connect(ShopConfig()) as shop:
        store = shop.store
    print(f"store {credentials.store}.myshopify.com, Admin API {credentials.api_version}")
    print(f"prices {'incl.' if store.taxes_included else 'excl.'} VAT; stock at location {store.location_id}")
    print(f"{len(store.publication_ids)} sales channel(s) where new products and collections are published")
    return 0


def cmd_catalog_sync(args: argparse.Namespace, settings: Any) -> int:
    ctx = build_context(settings, args.competitor)
    options = CatalogSyncOptions(
        root_urls=args.root_url,
        category_id=args.category,
        max_listing_pages=args.max_listing_pages,
        max_products=args.max_products,
        skip_products=args.skip_products,
        allow_mass_missing=args.allow_mass_missing,
        resume_within_hours=args.resume_hours,
    )
    with build_fetcher(settings, ctx.config, interval=args.request_interval) as fetcher:
        result = CatalogSync(ctx.adapter, fetcher, ctx.factory, ctx.competitor_id).run(options)
    print(json.dumps({"run_id": result.run_id, "status": result.status, **result.counters}, indent=2))
    if result.incomplete_reasons:
        print(f"incomplete ({len(result.incomplete_reasons)} reasons), first ones:")
        for reason in result.incomplete_reasons[:10]:
            print("  -", reason)
    return 0 if result.status == "succeeded" else 2


def cmd_price_refresh(args: argparse.Namespace, settings: Any) -> int:
    ctx = build_context(settings, args.competitor)
    options = PriceRefreshOptions(
        category=args.category,
        references=args.product,
        retry_failed_run_id=args.retry_failed,
        skip_fresh_hours=args.skip_fresh_hours,
        include_missing=args.include_missing,
        update_details=args.update_details,
        limit=args.limit,
    )
    with build_fetcher(settings, ctx.config, interval=args.request_interval) as fetcher:
        result = PriceRefresh(ctx.adapter, fetcher, ctx.factory, ctx.competitor_id).run(options)
    print(
        json.dumps(
            {"run_id": result.run_id, "status": result.status, "selected": len(result.product_ids), **result.counters},
            indent=2,
        )
    )
    return 0 if result.status == "succeeded" else 2


def cmd_match(args: argparse.Namespace, settings: Any) -> int:
    from competitor_catalog.matching.service import MatchingError, MatchingOptions, MatchingRun

    ctx = build_context(settings, args.competitor)
    try:
        result = MatchingRun(
            ctx.factory,
            ctx.competitor_id,
            build_matching_runtime(settings),
            MatchingOptions(args.mode, reembed=args.reembed, category_id=args.category),
            competitor_options=ctx.config.matching,
        ).run()
    except MatchingError as exc:
        print(f"refused: {exc.code}: {exc.message}", file=sys.stderr)
        return 2
    print(json.dumps({"status": result.status, **result.counters}, indent=2))
    return 0


def _product(session: Any, competitor_key: str, reference: str) -> Product:
    competitor = repo.get_competitor(session, competitor_key)
    if competitor is None:
        raise SystemExit(f"unknown competitor {competitor_key}")
    product = session.scalar(
        select(Product).where(Product.competitor_id == competitor.id, Product.catalog_reference == reference)
    )
    if product is None:
        raise SystemExit(f"product {reference} not found for {competitor_key}")
    return product


def cmd_prices(args: argparse.Namespace, settings: Any) -> int:
    factory = session_factory(settings)
    with transaction(factory) as session:
        product = _product(session, args.competitor, args.product)
        print(f"{product.catalog_reference}  {product.title}")
        if args.history:
            rows = [_obs_dict(o) for o in repo.price_history(session, product.id, args.quantity)]
        elif args.quantity is not None:
            rows = repo.price_for_quantity(session, product.id, args.quantity)
        else:
            rows = repo.latest_observations(session, product.id)
        if not rows:
            print("no observed price")
        for r in rows:
            band = f"[{_n(r['min_quantity'])}, {_n(r['max_quantity']) or '∞'}{']' if r['max_inclusive'] else ')'}"
            print(
                f"  {r['observed_at']:%Y-%m-%d %H:%M:%S%z}  run={r['scrape_run_id']}"
                f"  qty={band} {r['quantity_unit'] or ''}"
                f"  {r['price']} {r['currency']} /{_per(r)}  {r['tax_mode']}"
                f"{'  promo' if r['is_promotional'] else ''}"
            )
    return 0


def cmd_product(args: argparse.Namespace, settings: Any) -> int:
    factory = session_factory(settings)
    with transaction(factory) as session:
        product = _product(session, args.competitor, args.product)
        category = session.get(Category, product.category_id) if product.category_id else None
        data = {
            "id": product.id,
            "identity_key": product.identity_key,
            "catalog_reference": product.catalog_reference,
            "external_id": product.external_id,
            "url": product.url,
            "title": product.title,
            "description": product.description,
            "long_description": (product.long_description or "")[:300] + "...",
            "brand": product.brand,
            "category": {
                "id": category.id,
                "name": category.name,
                "external_id": category.external_id,
                "url": category.url,
            }
            if category
            else None,
            "category_path": _category_path(session, category),
            "attributes": product.attributes,
            "normalized_attributes": product.normalized_attributes,
            "images": product.images,
            "extra": product.extra,
            "status": product.status,
            "first_seen_at": str(product.first_seen_at),
            "last_seen_at": str(product.last_seen_at),
            "last_price_observed_at": str(product.last_price_observed_at),
        }
        print(json.dumps(data, indent=2, ensure_ascii=False, default=str))
    return 0


def _category_path(session: Any, category: Category | None) -> list[str]:
    path: list[str] = []
    while category is not None:
        path.insert(
            0, f"{category.name} [{category.kind}{', ' + category.external_id if category.external_id else ''}]"
        )
        category = session.get(Category, category.parent_id) if category.parent_id else None
    return path


def cmd_categories(args: argparse.Namespace, settings: Any) -> int:
    factory = session_factory(settings)
    with transaction(factory) as session:
        competitor = repo.get_competitor(session, args.competitor)
        cats = list(
            session.scalars(select(Category).where(Category.competitor_id == competitor.id).order_by(Category.id))
        )
        counts = dict(
            session.execute(
                select(Product.category_id, func.count())
                .where(Product.competitor_id == competitor.id)
                .group_by(Product.category_id)
            ).all()
        )
        children: dict[int | None, list[Category]] = {}
        for c in cats:
            children.setdefault(c.parent_id, []).append(c)

        def show(parent: int | None, depth: int) -> None:
            for c in sorted(children.get(parent, []), key=lambda c: c.name):
                n = counts.get(c.id)
                print(
                    f"{'  ' * depth}- {c.name} [{c.kind}{', ' + c.external_id if c.external_id else ''}]"
                    f"{f' ({n} products)' if n else ''}{' MISSING' if c.status == 'missing' else ''}"
                )
                show(c.id, depth + 1)

        show(None, 0)
        print(f"{len(cats)} categories, {sum(counts.values())} products")
    return 0


def cmd_runs(args: argparse.Namespace, settings: Any) -> int:
    factory = session_factory(settings)
    with transaction(factory) as session:
        if args.run:
            run = session.get(ScrapeRun, args.run)
            if run is None:
                raise SystemExit(f"run {args.run} not found")
            print(json.dumps(_run_dict(run), indent=2, default=str))
            statuses = session.execute(
                select(ScrapeRunItem.item_type, ScrapeRunItem.status, func.count())
                .where(ScrapeRunItem.scrape_run_id == run.id)
                .group_by(ScrapeRunItem.item_type, ScrapeRunItem.status)
            ).all()
            print("items:", {f"{t}/{s}": n for t, s, n in statuses})
            for item in session.scalars(
                select(ScrapeRunItem)
                .where(ScrapeRunItem.scrape_run_id == run.id, ScrapeRunItem.status.in_(["failed", "not_found"]))
                .limit(20)
            ):
                print(
                    f"  {item.status:<9} {item.item_type:<12} {item.url}\n"
                    f"            {item.error_type}: {item.error_message}"
                )
            return 0
        competitor_id = None
        if args.competitor:
            competitor_id = repo.get_competitor(session, args.competitor).id
        for run in repo.recent_runs(session, competitor_id, args.limit):
            print(
                f"#{run.id:<5} {run.operation:<17} {run.status:<9} {run.started_at:%Y-%m-%d %H:%M} "
                f"pages={run.pages_fetched}/{run.pages_failed}f cats={run.categories_seen} "
                f"products={run.products_seen} (+{run.products_created}) failed={run.products_failed} "
                f"obs={run.observations_created} credits={run.credits_used}"
            )
    return 0


def cmd_worker(args: argparse.Namespace, settings: Any) -> int:
    from competitor_catalog.services.dispatcher import Dispatcher, DispatcherConfig

    cmd_db_upgrade(args, settings)
    settings.require_scrapedo_api_key()
    dispatcher = Dispatcher(
        session_factory(settings),
        settings.competitor_config_dir,
        lambda config: build_fetcher(settings, config),
        DispatcherConfig.from_env(),
        matching=build_matching_runtime(settings),
    )
    if args.once:
        dispatcher.startup()
        dispatcher.tick()
        for thread in list(dispatcher.threads.values()):
            thread.join()
        return 0
    dispatcher.run_forever()
    return 0


def cmd_api(args: argparse.Namespace, settings: Any) -> int:
    import os

    import uvicorn

    from competitor_catalog.api.main import create_app

    cmd_db_upgrade(args, settings)
    app = create_app(settings)
    uvicorn.run(
        app,
        host=args.host or os.environ.get("API_HOST", "0.0.0.0"),
        port=args.port or int(os.environ.get("API_PORT", "8000")),
        log_config=None,  # keep our logging configuration (secret redaction)
        proxy_headers=True,
        forwarded_allow_ips="*",
        timeout_graceful_shutdown=5,  # open event streams (GET /events) never finish on their own
    )
    return 0


def cmd_export_openapi(args: argparse.Namespace, settings: Any) -> int:
    from competitor_catalog.api.openapi import export_openapi

    export_openapi(args.out)
    print(f"wrote {args.out}")
    return 0


def cmd_fetch(args: argparse.Namespace, settings: Any) -> int:
    config = load_competitor_config(settings.competitor_config_dir, args.competitor)
    with build_fetcher(settings, config, interval=0) as client:
        page = client.fetch(args.url)
    args.out.parent.mkdir(parents=True, exist_ok=True)
    args.out.write_text(page.text, encoding="utf-8")
    print(
        f"saved {len(page.text)} chars to {args.out} (final url {page.final_url}, cost {page.meta.get('request_cost')})"
    )
    return 0


# --------------------------------------------------------------------------- helpers


def _per(r: dict[str, Any]) -> str:
    unit = r["price_unit"] or r["price_basis"]
    qty = r.get("price_unit_quantity")
    return f"{_n(qty)} {unit}" if qty not in (None, 1) else unit


def _n(value: Any) -> str:
    if value is None:
        return ""
    return format(Decimal(value).normalize(), "f")


def _obs_dict(o: Any) -> dict[str, Any]:
    return {
        "observed_at": o.observed_at,
        "scrape_run_id": o.scrape_run_id,
        "min_quantity": o.min_quantity,
        "max_quantity": o.max_quantity,
        "max_inclusive": o.max_inclusive,
        "quantity_unit": o.quantity_unit,
        "price": o.price,
        "currency": o.currency,
        "price_unit": o.price_unit,
        "price_unit_quantity": o.price_unit_quantity,
        "price_basis": o.price_basis,
        "tax_mode": o.tax_mode,
        "is_promotional": o.is_promotional,
    }


def _run_dict(run: ScrapeRun) -> dict[str, Any]:
    return {c.name: getattr(run, c.key) for c in ScrapeRun.__table__.columns}


if __name__ == "__main__":
    raise SystemExit(main())

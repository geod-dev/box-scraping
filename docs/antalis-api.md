# Antalis pricing API ("Stock and Price Enquiry")

Antalis gives us, as a customer, prices that can differ from the public e-shop prices the
scraper reads. Its "Stock and Price Enquiry" web service returns them for many products per
call. The `api_price_refresh` task (operation C) stores them in `api_price_observations`,
**next to** the scraped prices (`scrape_observations`), which stay untouched.

Source: `AntalisStockAndPriceEnquiry` V1.4 (French) and V1.5 (same content, plus the production WSDL); the
authentication is described in `AntalisOrderRequest - V2.5.doc`. The Antalink profile works on
preprod and prod.

## Protocol

| | |
|---|---|
| Transport | HTTPS, SOAP 1.1, RPC/encoded, `SOAPAction: ""`, `Content-Type: text/xml` |
| Operation | `stockPriceCheck` (namespace `urn:Services.customerStockAndPriceService.customerStockAndPricePortType.customerStockAndPricePortType`) |
| Production | `https://etrade.antalis-commerce.com:1001/localhost/ProdSecureStockAndPriceCheck/SOAPServiceInstance/Services/customerStockAndPriceService/customerStockAndPricePortType/customerStockAndPricePortType` |
| Preprod | same URL on port `1000` |
| Authentication | HTTP Basic: user `CC_<customer number>_<user code>` (Antalink user), Antalink password |
| Rate limit | none (confirmed by the account owner) |

Request header (`InputParameters`): `enquiryType=S+P`, `userCode` (= Basic user),
`customerID` (the number inside the user name), `AntalisDeliveryAddressID` (optional: "often the
same number as the customer number" for a single delivery address; `ANTALIS_API_DELIVERY_ADDRESS_ID`,
empty by default), `orderType=N`, then `detailRow`: an array of `InputDetailRow` (`lineNr` 1..999,
`productID` = Antalis product number = e-shop SKU, `orderUnit`, `quantity`, `deliveryDate`).

`deliveryDate` is optional, but `available` (Y/N/P) and the availability lines are given **for the
requested delivery date**: the task sends the next working day (`options.api_pricing.delivery_days`,
`null` = no date). Availability lines are only sent for `Y` and `P`; `availableQty` is the
additional quantity of each line, not a running total.

Answer (`OutputParameters`): `currency`, header `errorID`, and per line `unitPrice` for
`priceQty` `priceUnit` (e.g. 92.35 per 1000 `ZSH`), `materialPrice` (line total excl. VAT),
`VAT`, `totalPrice` (incl. VAT), `discount` (% off the list price), `available` (Y/N/P),
`priceValidTill`, `errorID`, availability lines and additional pricing (`ZREO`, `ZSOC`...).

Error codes: `0000` none, `0001` error, `0004` unknown product, `0005` unknown order unit,
`0013` illegal quantity, `0016` product not available, `0088` Antalink profile required,
`0090` back-end down.

**One wrong line rejects the whole enquiry** (checked 2026-12-09): the header comes back with
`0001` and no currency, the wrong lines carry their own error (`0005`, `0013`, `0016`...), and
every other line comes back with `errorID` `0000` but unpriced (quantity 0, unit price 0, no
availability). The same lines asked without the wrong ones are priced.

Units: `ZSH` sheets, `ST` pieces, `ZRM` reams, `PAL` pallets, `ROL` rolls, `ZBL` bundles,
`KAR` cartons (the table "can be expanded" on request); the e-shop also uses `ZBX` (boxes) and `PAK`.
`orderUnit` is mandatory: an empty unit is refused (`0013`). Some units the e-shop shows are
refused too (`PAK`: `0013`), while `ZBX` was accepted for every product tried (2026-12-09),
whatever unit the price is given in (e.g. 666723 asked in `ZBX` is priced per 500 `ST`).

## How the task asks

For each active Antalis product with a catalog reference, one line: `productID` = catalog
reference, `orderUnit` = the price unit the e-shop page shows (`products.extra.price_unit.unitCode`),
`quantity` = its minimum order quantity (`minOrderQty`, else 1); a product without unit on the
e-shop is asked in `fallback_unit` (`ZBX`), quantity 1. Lines go in batches of
`options.api_pricing.batch_size` (100) per enquiry, with no pause between enquiries.

* An enquiry rejected with `0001` is asked again without its wrong lines, which keep their
  answer (`enquiries_rejected` in the job counters).
* A line refused for its unit or quantity (`0005`, `0013`) or answered without a price is asked
  again once in `fallback_unit`, quantity 1 (`unit_retries`; the first answer is kept in the
  observation's `details.first_attempt`).
* A line refused for another reason is stored with `error_code`/`error_message` and no price
  (it is an answer, not a job failure).
* A failed enquiry (network, HTTP 5xx, SOAP fault) is retried `max_attempts` times; if it
  still fails its products are counted failed (job `partial`). Three failed enquiries in a
  row stop the job. HTTP 401/403 stops it at once (`failed`).

## Configuration

`config/competitors/antalis_fr.yaml`, `options.api_pricing`: `enabled`, `url`, `batch_size`,
`request_interval_seconds`, `timeout_seconds`, `max_attempts`, `delivery_days`, `fallback_unit`.
Environment (never committed):
`ANTALIS_API_USER`, `ANTALIS_API_PASSWORD`, optional `ANTALIS_API_CUSTOMER_ID`, `ANTALIS_API_URL`.
Without the credentials the task is listed as unavailable (`api_pricing_not_configured`).

## Checking the connection

```bash
uv run catalog-scraper antalis-api-check 402704 400875 --raw     # one enquiry, nothing stored
uv run catalog-scraper antalis-api-check 385709:ZSH:2500 402704:ZBX:1 --delivery-date none
uv run catalog-scraper antalis-api-check --diagnose 402704:ZBX:1 400875:ROL:10 402705:ST:1 547905:ST:1
uv run catalog-scraper api-price-refresh --product 402704         # stores the answers
```

`--diagnose` asks the same lines five ways (as the task does, without delivery date, with the
customer number as delivery address, in the fallback unit, in `ST`) and prints a summary of what
each variant priced. In production: Coolify > the `worker` service > Terminal, then
`catalog-scraper antalis-api-check --diagnose ...` (the image's entrypoint is the CLI).

**Network:** Antalis has no IP allow-list, but it listens on ports 1000/1001 only, and the
development office network blocked outbound ports other than 80/443 on 2026-12-07 (checked
against portquiz.net); on 2026-12-09 the checks ran from the workstation. If the connection
times out, run them from the server.

**History.** The first production run (job 16, 2026-11-24, 1474 products) priced nothing:
~1,416 error-free lines came back at unit price 0 and the rest were refused (`0013`, `0016`,
`0004`): every enquiry held a few wrong lines, which rejected it whole. Until Antalis's update of
2026-12-09 even single valid lines were refused with `0001`; since then lines with a valid unit
are priced, with their availability (`Y`, or `P` with the date the rest comes), and the task sets
the wrong lines apart.

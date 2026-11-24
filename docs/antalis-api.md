# Antalis pricing API ("Stock and Price Enquiry")

Antalis gives us, as a customer, prices that can differ from the public e-shop prices the
scraper reads. Its "Stock and Price Enquiry" web service returns them for many products per
call. The `api_price_refresh` task (operation C) stores them in `api_price_observations`,
**next to** the scraped prices (`scrape_observations`), which stay untouched.

Source: `AntalisStockAndPriceEnquiry - V1.5.doc` (shared info: `AntalisOrderRequest - V2.5.doc`).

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
`customerID` (the number inside the user name), `AntalisDeliveryAddressID` (empty),
`orderType=N`, then `detailRow`: an array of `InputDetailRow` (`lineNr` 1..999,
`productID` = Antalis product number = e-shop SKU, `orderUnit`, `quantity`).

Answer (`OutputParameters`): `currency`, header `errorID`, and per line `unitPrice` for
`priceQty` `priceUnit` (e.g. 92.35 per 1000 `ZSH`), `materialPrice` (line total excl. VAT),
`VAT`, `totalPrice` (incl. VAT), `discount` (% off the list price), `available` (Y/N/P),
`priceValidTill`, `errorID`, availability lines and additional pricing (`ZREO`, `ZSOC`...).

Error codes: `0000` none, `0001` error, `0004` unknown product, `0005` unknown order unit,
`0013` illegal quantity, `0016` product not available, `0088` Antalink profile required,
`0090` back-end down.

Units: `ZSH` sheets, `ST` pieces, `ZRM` reams, `PAL` pallets, `ROL` rolls, `ZBL` bundles,
`KAR` cartons; the e-shop also uses `ZBX` (boxes). An empty unit = the product's sales unit.

## How the task asks

For each active Antalis product with a catalog reference, one line: `productID` = catalog
reference, `orderUnit` = the price unit the e-shop page shows (`products.extra.price_unit.unitCode`),
`quantity` = its minimum order quantity (`minOrderQty`, else 1). Lines go in batches of
`options.api_pricing.batch_size` (100) per enquiry, with no pause between enquiries.

* A line refused with `0005` (unknown unit) is asked again once with an empty unit.
* A line refused for another reason is stored with `error_code`/`error_message` and no price
  (it is an answer, not a job failure).
* A failed enquiry (network, HTTP 5xx, SOAP fault) is retried `max_attempts` times; if it
  still fails its products are counted failed (job `partial`). Three failed enquiries in a
  row stop the job. HTTP 401/403 stops it at once (`failed`).

## Configuration

`config/competitors/antalis_fr.yaml`, `options.api_pricing`: `enabled`, `url`, `batch_size`,
`request_interval_seconds`, `timeout_seconds`, `max_attempts`. Environment (never committed):
`ANTALIS_API_USER`, `ANTALIS_API_PASSWORD`, optional `ANTALIS_API_CUSTOMER_ID`, `ANTALIS_API_URL`.
Without the credentials the task is listed as unavailable (`api_pricing_not_configured`).

## Checking the connection

```bash
uv run catalog-scraper antalis-api-check 402704 400875 --raw     # one enquiry, nothing stored
uv run catalog-scraper antalis-api-check 385709 --unit ZSH --quantity 2500
uv run catalog-scraper api-price-refresh --product 402704         # stores the answers
```

**Open point (2026-11-24):** `etrade.antalis-commerce.com` did not answer from the development
workstation (TCP connection timeout on ports 1000, 1001 and 443), most likely an IP allow-list
on the Antalis side. The client follows the WSDL of the documentation; the parser matches
elements by local name and resolves SOAP multi-references, but it has not yet been run against
a real answer. Run `antalis-api-check` from the server first, and ask Antalis to allow its IP
if it times out too.

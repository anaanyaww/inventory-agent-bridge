# Zoho Inventory API: what the docs say vs. what the API does

Verified against a live Free-plan org in the India data center on 2026-12-12 with
`scripts/probe_api.py` (23 API calls). Sanitized responses are saved in `tests/fixtures/`.
Where the docs and the live API disagree, the connector follows the live behavior and
the fake Zoho in `tests/fakes/` copies it.

## Limits and errors

| Topic | Docs | Observed / design consequence |
|---|---|---|
| Per-minute limit | 100 requests/min per org; breach gives HTTP 429 code 44, and the org is "blocked" | We cap ourselves at 60/min. The probe hit *our* cap and failed fast with `retry in 27s`; Zoho never saw a breach. |
| Daily limit | Free plan 1000/day; code 45 | We budget 800 in a rolling 24 h window, shared by all local processes. |
| Concurrency | Free plan 5; code 1070 | Semaphore of 3; one retry on code 1070. |
| Rate-limit headers | Not documented | None observed, so a local ledger is the only source of truth. |
| Error envelope | `{"code": <n>, "message": ...}` | Validation errors come back as HTTP 400 with code 2, e.g. `Invalid value passed for Description` when the text has ASCII control characters (terminal escapes). Zero-width and bidi characters are **accepted and stored**, so the connector strips them itself. |

## OAuth

| Topic | Docs | Observed |
|---|---|---|
| `state` echoed on redirect | Not documented | Echoed, so the CSRF check works. |
| PKCE (S256) | "Optional, recommended" for server apps | Accepted together with the client secret. |
| `api_domain` in token response | Example shows `.com` | `https://www.zohoapis.in` for the India DC. |
| `localhost` redirect URI | Not documented | `http://localhost:8765/oauth/callback` works. |
| Token mint limit | 10 access tokens per 10 min | Access token is persisted and refreshed single-flight across processes. |

## Items

- The `/items` list carries `stock_on_hand`, `available_stock`, `actual_available_stock`
  and **`available_for_sale`**. A full page of 20 items is about 39 KB, 77 fields per item.
- `available_for_sale` = `stock_on_hand` − units committed to **confirmed** sales orders.
  Example: the Rust Handloom Kurta has 6 on hand, 5 committed and 1 for sale. Draft orders
  don't commit stock.
- `filter_by=Status.Lowstock` works, but it compares **on-hand** stock with `reorder_level`,
  so committed units are ignored. `get_low_stock_report` uses `available_for_sale` instead,
  which is the number a merchant can still sell, and says so in its output.
- Filters that work: `search_text` (name or SKU), `sku` (exact), `name_contains`,
  `sort_column` + `sort_order`.
- Item detail adds `committed_stock` and `available_for_sale_stock`. It has **no per-location
  block** on the Free plan (1 location), so the connector reports org-level stock.
- Zoho stores invisible characters as typed (`'Khadi Cap​'`), so outputs must be cleaned.

## Sales orders

- The list has **no line items**. Line items need `GET /salesorders/{id}`, one call per order.
- The list **includes the customer's `email`** and `salesperson_name`. The connector never
  copies these fields out (allowlist).
- The docs list no filters, but **all of these work server-side** (counts checked against the
  seed): `filter_by=Status.Confirmed|Status.Draft`, `status`, `search_text`,
  `reference_number`, `salesorder_number`, `date_start` + `date_end`, `item_id` (orders
  containing an item), and `customer_name_contains` / `customer_name_startswith`.
  `customer_name` itself is an **exact** match ("Rohan" returns 0, "Rohan Das" returns 2);
  the live smoke test caught this, and the fake Zoho now mirrors it. So `search_sales_orders` never needs a client-side scan.
- **`filter_by` overrides every other filter.** `filter_by=Status.All&customer_name_contains=Rohan`
  returns all 18 orders, and `filter_by=Status.Confirmed&customer_name_contains=Vikram` returns 13.
  Use `status=confirmed|draft` instead: it combines correctly with customer, item and date filters
  (`item_id + status=confirmed + date_start` returned exactly SEED-013). The fake Zoho mirrors
  this, so a regression back to `filter_by` fails the tests.
- Statuses seen: `draft`, `confirmed`. Detail also has `shipped_status` (`pending`),
  `invoiced_status` (`not_invoiced`) and `paid_status`.
- Detail includes `billing_address`, `shipping_address`, `contact_persons` and other PII.
  None of it is exposed.

## Writes

- `POST /inventoryadjustments` works on the **Free plan**. With `adjustment_type=quantity`,
  the adjustment is applied immediately (`status: "adjusted"`); there is no draft or approval
  step in Zoho. Human approval therefore has to happen *before* the call, which is the
  connector's propose → approve → execute flow.
- `reference_number` is accepted on adjustments. The connector sets it to the proposal id, so
  any adjustment can be traced back to its approval.
- The probe made a +1 then −1 adjustment on `DT-SOC-001`, so the net change is zero.

## Fixture hygiene

Responses carry the org owner's name, email and user ids in fields such as `created_by_name`,
`commented_by` and `submitted_by_email`. `scripts/probe_api.py` scrubs these and replaces the
real organization id. `tests/unit/test_fixtures_hygiene.py` fails the build if any fixture
holds a non-`example.com` email or an unscrubbed person field.

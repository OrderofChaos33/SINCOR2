## What this fixes

The buy page said "Checkout runs through PayPal," but the only PayPal code on the production app was a legacy stub (`/api/payment/paypal/create-order`) that fabricated a `PAY-XXXXXXXX` order id and a `paypal.com/checkoutnow?token=...` URL that PayPal never issued. No PayPal payment could complete. This PR adds the PayPal Orders v2 redirect flow beside the existing x402/USDC rail.

## How it works

1. `GET /paypal/buy/<resource_id>` resolves the price **server-side** — packs from `PACK_SKUS` (the same table x402 uses), plans from `PLAN_PRICE_CENTS` — creates an Orders v2 order and redirects to PayPal's approve link. An unknown resource id is a 404.
2. `GET /payment/paypal/return?token=<order_id>` captures the order, verifies the captured amount is at least the order amount, marks the order captured exactly once (SQLite, `WHERE status!='captured'`), and emails the owner and the buyer.
3. Replays redirect to `/payment/success` without double-recording. A declined or amount-mismatched capture records the failure and charges nothing further.

No CSP change is needed: the flow is a top-level redirect, not an embedded SDK.

## Activation

Set these on the Railway service (Variables tab) and redeploy:

| Variable | Value |
|---|---|
| `PAYPAL_REST_API_ID` | PayPal REST app client ID (live app) |
| `PAYPAL_REST_API_SECRET` | PayPal REST app secret (live app) |

`PAYPAL_ENV` defaults to `live` when unset — PayPal credentials are environment-specific, so a sandbox client id against the live API fails at token time rather than quietly sending buyers to a sandbox page. Set `PAYPAL_SANDBOX=true` to test against sandbox.

### Sales tax

Iowa is the home state, so the remote-seller $100,000 threshold does not apply: tax applies from the first taxable sale. Iowa taxes SaaS and specified digital products, with a commercial-enterprise exemption (Iowa Code 423.3(104)) for business buyers who provide a certificate.

| Variable | Value |
|---|---|
| `SINCOR_TAX_RATE` | `0.07` for the 6% state plus 1% Clinton local option (confirm the current local rate) |
| `SINCOR_TAX_LABEL` | `Iowa sales tax` (optional) |

PayPal orders send `item_total` and `tax_total` in the Orders v2 amount breakdown, store the tax on the order, and verify the captured total (item plus tax) before marking it paid. `/buy` shows the tax note and the exemption-certificate line only when a rate is configured. Terms now include a sales tax clause.

The flat rate is a stopgap until a tax engine is connected; Stripe Tax is the card-side path. USDC orders remain tax-inclusive in the quoted price.

### B2B checkout gate and Form 31-014

Every PayPal link now opens `/checkout/<resource_id>` first:

1. **Billing profile** — legal business name, street address, city, state, ZIP, email.
2. **Jurisdiction** — Iowa buyers are taxable; buyers outside Iowa are zero until nexus.
3. **Optional digital Form 31-014** — all purchaser fields, tax ID type and number, business type, product description, scope, signer name and title, the perjury attestation, signer IP, and a three-year expiry. The tax ID is encrypted with Fernet; if `SINCOR_TAX_ID_KEY` is missing the certificate is refused rather than stored in plaintext.
4. **One `calculate_totals()`** — 6% state plus the ZIP local option rate (TaxJar when configured, `SINCOR_IA_LOCAL_RATE` otherwise). PayPal reads it; Stripe and x402 must read the same function.
5. **Immutable ledger** — every capture writes subtotal, tax, total, rail, external transaction id, jurisdiction, and exemption to `order_tax_ledger`.

| Variable | Value |
|---|---|
| `SINCOR_TAX_ENABLED` | `true` once the Iowa permit is active (default `false`: no tax is charged and the page says registration is in progress) |
| `SINCOR_IA_LOCAL_RATE` | `0.01` for Clinton; confirm the ZIP's local option rate |
| `SINCOR_TAX_ID_KEY` | output of `python -m sincor2.billing_tax keygen` |
| `SINCOR_TAX_ID_KEY_FILE` | alternative to `SINCOR_TAX_ID_KEY`: a path on the volume (e.g. `/data/tax_id.key`); the first worker creates the key there with 0600 and reuses it |
| `TAXJAR_API_KEY` | optional: enables ZIP-level local rate lookup |
| `SINCOR_BILLING_DB` | optional path for `billing.db` (default `data/billing.db`) |

Stripe is out of scope by owner decision (2026-12-11): PayPal is the fiat rail, and its own checkout covers cards, Apple Pay, Venmo, and crypto balances. The dormant Stripe processor code is not mounted and no page advertises it. x402 remains tax-inclusive because it has no per-buyer billing profile yet; that is the remaining rail gap.

### Copy truth

Stripe was still advertised on the public site after the owner dropped it. This PR removes the last dead payment paths instead of leaving them for the next mount:

- deleted `templates/buy_converting.html` and `templates/buy_stripe.html` (both rendered a Stripe checkout for an endpoint that 404s), and removed the `buy_page()` branch that could serve them;
- replaced the "Connect Stripe" card and its dead `connectPayments()` handler on `/professional-dashboard` with the real rails;
- `/pricing` now says card, Apple Pay, Venmo, and crypto-balance payments run through PayPal; `/docs`, `/sitemap`, the WebBuilder FAQ, and the privacy policy say the same, and the "credit card required" line is gone.

### Brand lockup

The nav and footer used a 1024px hornet JPEG squeezed into a 58px tile, and the home hero floated a black-backed 3D PNG above left-aligned copy. Nav and footer use `templates/_brand.html`: the founder's spider inside a gold hexagon, plus the SINCOR wordmark and a tracked "Business Solutions" subline (scaled by CSS). The home hero uses the founder's transparent chrome lockup (`sincor_lockup.webp`, cut from the 1728px artwork), left-aligned with the copy with no black box. The nav spider is cut from that same lockup and lit with a gold rim so it reads at 44px. The hero lockup is left-aligned with the headline, the two status pills now sit on one line, and the brand is crisp at every size. `tests/pytest/test_brand_lockup.py` pins the bitmap versions out.

Until the two credentials are present, the rail is invisible: `/buy` shows USDC only and `/paypal/buy/...` answers 503 with a clear message. The USDC rail is untouched and stays live.

## Tests

52 new hermetic tests (`httpx.MockTransport` and temp SQLite, no network, no keys): 14 in `test_billing_tax.py`, 8 in `test_checkout_gate.py`, 17 in `test_paypal_checkout.py`, 6 in `test_sales_tax.py`, 7 in `test_payment_copy.py`:

- pack and plan price resolution; unknown ids rejected
- order creation body and approve URL
- capture success, declined capture, amount parsing
- idempotent `mark_captured`
- live-by-default and sandbox-flag selection
- route redirect, 503 when unconfigured
- the real `mvp_app` `/buy` page shows the ten PayPal links with credentials and none without
- tax breakdown on the PayPal order, taxed-total capture, tax stored on the order
- 7% tax math on the pack prices, half-up cent rounding, invalid-rate fallback
- the `/buy` tax note appears only when a rate is configured
- billing profile validation, ZIP local-rate resolution, zero tax outside Iowa
- Form 31-014 fields, encrypted tax ID, missing-key refusal, three-year expiry
- checkout gate: profile required before PayPal, exemption zeroes tax, ledger row written on capture
- the five public pages render without "Stripe" or "credit card required", and `/pricing` and `/guides` name PayPal

Also run green on this branch: `test_rail_pay_page.py` (26 incl. `/health` mount status), `test_pricing_page.py`, `test_d2_buyer_flow.py`, `test_onramp.py` (40).

## Not in this PR

- Stripe is not integrated, by owner decision. The dormant processor code is untouched and unmounted.

## Cleanup included

The fabricated legacy route is deleted in this PR, not deferred. `POST /api/payment/paypal/create-order` in `src/sincor2/blueprints/payments.py` invented a `PAY-XXXXXXXX` id locally and returned a `paypal.com/checkoutnow` URL PayPal never issued; it was mounted only by the legacy `app.py`, never by production `mvp_app`, but it is a trap for any future mount. The route and its dead imports are gone, its test now pins the path at 404 so it cannot quietly return, and `docs/api/README.md` documents the real `/paypal/buy/<resource_id>` flow instead of the fake preview.

Refs #207

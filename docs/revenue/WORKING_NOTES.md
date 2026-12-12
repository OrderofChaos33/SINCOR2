# Working notes — SINCOR diagnosis, PayPal, tax, memory ledger

## State at 2026-12-11 22:11
- Branch `fix/payment-truth-copy` = PR #820 (draft): PayPal Orders v2, stub deleted, sales tax line, B2B checkout gate.
- Branch `feat/memory-ledger` = PR #821 (draft): append-only memory ledger, 9 tests.
- Repo /home/ubuntu/sincor2. Venv /home/ubuntu/venv (requirements.txt installed).
- Tests: 102 payment tests green.

## Original diagnosis facts (verified)
- Treasury 0x09E2891432827D8835d2E9b83B25e2a5ba9612Ac: 0.00 USDC, 0.000154 ETH, nonce 382. Legacy 0xAf9B539D8043C634b7E611818518BA7E850F289e also 0.
- USDC inflows 0 across 3.5M Base blocks (~80 days).
- AXM 0x4c3fb66f14fbaa2088c9ae91017ba770da53715a and SINC 0xe1D836087F6573b665d25CE088793E916D7892f8: 0 DEX pairs.
- Marketplace 253 tasks: 215 self-posted, 26 one wallet, 12 unattributed; 158 expired, 56 settled, 26 open, 13 auction.
- Repo 2,321 files, 1,965 commits, 565 test files, 1 star, 0 forks. Issue #207 open.
- KPI file 2026-09-01: sent 0, checkout_clicks 0, realized_tx_hash null.
- No analytics; password login disabled; Stripe route 404 on live; legacy PayPal stub fabricated order IDs (now deleted in PR #820).
- Buy prices: packs 297/997/2997/497, digital 97/297/147, plans 297/997/2997. Roster caps 10/25/unlimited.
- Live entry railway_start.py -> sincor2.mvp_app.app; buy route mvp_blueprints/billing.py:230.

## Iowa tax facts (verified from Iowa DOR, 11 Dec 2026)
- $100k threshold is remote-seller only. In-state Iowa business: no threshold; collect from first taxable sale.
- $1,200 use-tax registration threshold applies to purchases, not sales collection.
- Iowa taxes SaaS, prewritten/custom software, specified digital products (since 2019).
- Commercial-enterprise exemption Iowa Code 423.3(104): for-profit businesses, insurance, financial institutions, professions (medical, dental, law, farming) if used exclusively by them; buyer must provide a certificate.
- Form 31-014 = Iowa Sales/Use/Excise Tax Exemption Certificate; valid up to 3 years.
- Filing: monthly if >= $1,200/yr tax collected; annual below; monthly due last day of following month.
- Clinton combined rate 7% (6% state + 1% local option) — confirm current rate.
- GovConnectIowa = permit application; no fee. SSTRS for multi-state registration.

URLs:
- https://revenue.iowa.gov/taxes/tax-guidance/sales-use-excise-tax/remote-sellers-marketplace-facilitators
- https://revenue.iowa.gov/taxes/tax-guidance/sales-use-excise-tax/taxation-specified-digital-products-software-and-related-services
- https://revenue.iowa.gov/taxes/file-my-taxes/business-taxes/filing-frequency-return-due-dates
- https://revenue.iowa.gov/taxes/tax-guidance/sales-use-excise-tax/sales-and-use-tax-permit-return-filing-and-payment-changes
- https://revenue.iowa.gov/taxes/tax-guidance/sales-use-excise-tax/local-option-sales-tax-lost
- Form: https://revenue.iowa.gov/media/2265/download

## Implemented 2026-12-11 (PR #820 branch)
- src/sincor2/billing_tax.py: profiles, Form 31-014 certificates (Fernet tax ID, 3-yr expiry), calculate_totals (6% + ZIP local via TaxJar or SINCOR_IA_LOCAL_RATE), SINCOR_TAX_ENABLED gate (default false), checkout_note, order_tax_ledger, keygen CLI.
- src/sincor2/blueprints/checkout.py + templates/checkout.html: /checkout/<resource_id> billing gate.
- paypal_buy.py: requires session billing_profile_id, redirects to checkout, uses calculate_totals, stores profile/jurisdiction/exemption, writes ledger on capture.
- mvp_app.py: mounts checkout_bp, RAIL_MOUNT_STATUS['checkout'], context note from billing_tax.checkout_note.
- buy.html: PayPal links -> /checkout/<rid>.
- terms.html: sales tax clause.
- tests: test_billing_tax.py (12), test_checkout_gate.py (8), test_paypal_checkout.py (17), test_sales_tax.py (6).
- PR #821 memory ledger: src/sincor2/memory_ledger.py + 9 tests.

## Env vars for Court (Railway)
- PAYPAL_REST_API_ID, PAYPAL_REST_API_SECRET (live)
- SINCOR_TAX_ENABLED=true (after permit)
- SINCOR_IA_LOCAL_RATE=0.01
- SINCOR_TAX_ID_KEY=<python -m sincor2.billing_tax keygen>
- TAXJAR_API_KEY optional
- SINCOR_BILLING_DB optional (default data/billing.db)
- STRIPE_AUTOMATIC_TAX=true when Stripe mounted
- Railway data/ is ephemeral unless a volume is mounted.

## Not done
- Stripe not mounted on mvp_app; existing processor + Stripe Tax flag only.
- x402 tax remains tax-inclusive; no per-buyer billing profile for anonymous calls.
- PDF export of signed 31-014 not built.
- PRs #820/#821 not merged/deployed.

## Report and memo
- /home/ubuntu/sincor_report/SINCOR_revenue_diagnosis.md
- /home/ubuntu/sincor_report/SINCOR_Iowa_sales_tax_setup.md
- Charts: marketplace_reality.png, path_to_100k.png

## 2026-12-11 late — brand + checkout verification
- PR #820 (ready, not draft) now has: PayPal Orders v2, B2B gate, tax, Stripe removal, brand lockup, spider favicon.
- Brand: `templates/_brand.html` (hexagon + spider + wordmark) in nav/footer; home hero uses `/static/sincor_lockup.webp` (transparent 1489.png art, 1200px); nav spider `/static/sincor_spider_mark.webp` (512, cut from 1489); favicon `sincor_favicon.png` (128, circular badge 1543) + `favicon.svg` embedded base64; `sincor_nav_icon.png` 512 badge.
- Tests: `test_brand_lockup.py` pins no old hero/hornet images; `test_payment_copy.py` pins no Stripe on 5 public pages.
- Payment links crawl: 38 links across /, /buy, /pricing, /store, /products, /docs, /sitemap, /venom — all 200.
- Route map to verify: GET /checkout/<rid>, POST /checkout/<rid> -> 303 /paypal/buy/<rid>; GET /paypal/buy/<rid> -> 303 approve; GET /payment/paypal/return?token=<order> -> capture; GET /api/payment/paypal/status/<order>; GET /payment/paypal/cancel.
- `paypal_buy._client()` returns `pp.PayPalClient()` with no injection; for E2E stub patch `pp.httpx.Client` with MockTransport.
- Mock endpoints: POST /v1/oauth2/token; POST /v2/checkout/orders (echo amount); POST /v2/checkout/orders/{id}/capture; GET /v2/checkout/orders/{id}.
- parse_capture needs status COMPLETED + purchase_units[].payments.captures[].amount.value/id/status.
- Checkout POST fields: billing profile + optional 31-014; session key billing_profile_id; tax gate SINCOR_TAX_ENABLED=true.

## 2026-12-12 00:00 — merged and deployed
- #820 and #821 merged to main; CI green (python, forge, codeql).
- Tag `revenue-hardening-2026-12-11` pins the verified work.
- Live check: `/checkout/<rid>` 200 for all 10 packs/plans; `/buy` has 10 PayPal links, 0 Stripe; new brand lockup + spider favicon serving; homepage old assets gone.
- Live smoke: POST `/checkout/rail-pack-webbuilder_site` -> 303 `/paypal/buy/...`; GET `/paypal/buy/...` -> 502 with PayPal live API error `invalid_client` ("Client Authentication failed"). So `PAYPAL_REST_API_ID/SECRET` on Railway are sandbox credentials (or a revoked live app) while `PAYPAL_ENV` is unset/live.
- Fix: if the PayPal app page was the Sandbox tab, set `PAYPAL_ENV=sandbox` in Railway. If it was Live, regenerate Live REST credentials and update the two vars.
- `SINCOR_TAX_ENABLED` still unset on Railway (checkout correctly says registration in progress). Set `SINCOR_TAX_ENABLED=true`, `SINCOR_IA_LOCAL_RATE=0.01`, `SINCOR_TAX_ID_KEY_FILE=/data/tax_id.key` when the Iowa permit is active.
- Screenshots: `docs/revenue/screenshots/live_home.png`, `live_checkout.png`.

## 2026-12-12 — full business re-audit
- Report: `docs/revenue/audit-2026-12-12/SINCOR_business_reaudit_2026-12-12.md` (with `audit_paths_100k.png`, `audit_mrr_mix.png`).
- Key findings: live PayPal REST still `invalid_client` (mode=live); NCP links for VENOM $3.5k/$9.5k work; homepage claims 1.5M AXM vs 20k funded; pricing CTAs go x402-only; 98 tasks, 71 platform-posted, 0 external agents; 0 USDC treasury; lead fixture has 3 example.com rows; tax engine taxes services uniformly at 7%; no PayPal recurring billing; /venom 11.6MB; 4 nav 404s; sitemap 1 URL; no analytics.

## 2026-12-12 — Builder F-to-A checklist review (in progress)
- Checklist source: `/home/ubuntu/upload/f-to-a-checklist-2026-12-12.md`. Review verdict: approve direction, amend facts, execute in-repo items.
- Fact corrections: `/sitemap.xml` already has 35 URLs on one line (not 1; `grep -c "<loc>"` counts lines). Homepage has 33 internal links, all 200; direct `/platform` `/economy` `/defi` `/tokens` are 404 but not linked from the homepage nav (nav uses `/#platform`, `/#tokens`, `/#defi`). Need full crawl result for other pages.
- Unverified in checklist: 3,125 CRM records, 53 warm replies, Jeremy Green 15% window, Pendle finding, W-250 fix, 821 branches, Meta One Max $500/mo. Need receipts.
- Blocked on Court: item 1 PayPal live REST keys / PAYPAL_ENV=sandbox; item 3 W-250 receipt; items 9–12 CRM/lead bank and sends; item 12 case study needs first sale.
- Can complete: item 2 pricing CTAs (context processor `pay_url` added to mvp_app.py), item 4 NCP ledger script, item 5 refund page, item 6 VENOM Pilot one-pager, item 7 fulfillment checklist, item 8 per-SKU tax map, item 13 nav fixes, item 14 VENOM page weight (parts decode to MP4; template line 359), item 15 sitemap additions + analytics, item 10 sequence doc.
- Decisions recommended: D1 bind to /status (20,000), D2 70/day cap governs until domain warms, D3 freeze yes, D4 VENOM Pilot first, D5 use NCP for sales now + live REST keys today.

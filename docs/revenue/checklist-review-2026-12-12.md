# Review: The F to A Checklist

Reviewer: Manus, acting as founding engineer. Date: 2026-12-12. Source: `/home/ubuntu/upload/f-to-a-checklist-2026-12-12.md` (Builder, 12 December 2026).

## Verdict

**Approved with amendments.** The checklist aims at the right thing — one collected sale — and its standing rule is correct: a builder's report is not a receipt. Fifteen items is more than the sale needs, but only two of them are on the buyer's path today: the payment rail (item 1) and a concrete offer to say yes to (item 6). Everything else is either already done, waiting on Court, or should be cut.

I completed every in-repo item that does not require Court's credentials, CRM, or send word. Seven items are code-complete and tested; one is live-verified only after deploy; five are blocked on Court; two need a first sale to produce their receipt.

## Three factual corrections

1. **The sitemap was not one URL.** `/sitemap.xml` already listed 35 paths on a single line. `grep -c "<loc>"` returns 1 because the XML is one line, not because there is one URL. It now lists 41 paths, including `/refunds`, `/venom/pilot`, `/store`, `/venom`, and `/marketplace`.
2. **There are no nav 404s.** A crawl of 11 key pages found 132 unique internal links and **all 132 return 200**. The nav uses `/#platform`, `/#tokens`, and `/#defi`. The bare paths `/platform`, `/economy`, `/defi`, and `/tokens` were 404 when typed directly, but they were never linked from the nav. They now 302 to the matching home-page anchors, so the receipt is real either way.
3. **The homepage pool number is still wrong.** It hardcodes 1,500,000 AXM while `/status` reports 20,000 funded and 14,264 available. This is decision D1, not a build item, and it should not ship another day as-is.

## Claims that need receipts before they go in a sales asset

The checklist treats these as facts. I could not verify them from the repo or the live site, and they should not be repeated to a buyer until someone produces the record:

- 3,125 CRM records and 53 substantive replies — no CRM export in the repo.
- Jeremy Green's 15% partner window to Jan 8, 2027 — no written agreement found.
- The Pendle finding as "real and PoC-backed" — no PoC or disclosure record found in the repo.
- The W-250 fix "in progress tonight" — no issue, branch, or commit identified.
- 821 local branches — not verifiable from the remote; irrelevant to the sale.
- Meta One Max at $500/month — no billing record found.

This is not a accusation. It is the checklist's own rule applied to the checklist: a claim without a receipt is a lead, not a fact.

## Decisions for Court — recommended answers

| # | Decision | Recommendation | Why |
|---|---|---|---|
| D1 | Homepage pool number | **Bind to `/status` (20,000 funded).** | A public number that contradicts the status page is a trust leak on the first page a buyer sees. Fix the copy; do not keep two truths. |
| D2 | Send volume | **70/day governs.** | 107 fresh sends a day on a cold domain risks the whole domain before the first sale. 70/day still clears 3,125 leads in about 45 sending days. |
| D3 | 30-day freeze on non-revenue work | **Yes, in force.** | The audit's own conclusion: new surfaces are not the constraint. The sale is. |
| D4 | Lead offer | **VENOM Pilot first.** | It is the only offer with a live payment link, a concrete 14-day deliverable, and a credit path to the $9,500 Flagship. |
| D5 | PayPal app | **Live keys today; NCP carries sales until the probe passes.** | NCP links already take cards. Do not block revenue on the REST app while it is being fixed. |

## Item-by-item status

Legend: **DONE** = code merged and tested; **LIVE** = needs deploy and a live probe; **COURT** = blocked on Court; **SALE** = receipt requires the first sale.

### A. Money path

| # | Item | Status | Evidence / next step |
|---|---|---|---|
| 1 | PayPal REST credentials | **COURT** | Code is ready. Set `PAYPAL_REST_API_ID`, `PAYPAL_REST_API_SECRET`, and `PAYPAL_ENV=live` on the Railway service serving getsincor.com. Probe: `/checkout/rail-pack-webbuilder_site` returns a PayPal approve URL, not a 502. NCP links carry sales meanwhile. |
| 2 | Pricing CTAs point at checkout | **DONE / LIVE** | All 10 pricing buttons now call `pay_url()`: `/checkout/<id>` when PayPal is configured, `/rail/pay/<id>` otherwise. The USDC wallet link is the secondary option. Tests assert both states. Homepage product cards contain no payment links, so there was nothing else to convert. |
| 3 | Post-sale chain + W-250 | **PARTIAL / COURT** | The post-sale chain exists: PayPal capture writes the order + tax ledger, emails buyer and ops, and creates the intake. The W-250 fix cannot be verified without the issue or branch. Send the reference. |
| 4 | NCP sales recorded by hand | **DONE** | `scripts/record_ncp_sale.py` resolves the server price, applies the SKU tax map, writes the immutable ledger, and is idempotent. Dry run verified: VENOM Pilot = $3,500, service, 0% tax. |
| 5 | Refund page | **DONE / LIVE** | `/refunds` returns 200, is linked in the footer under Company, and is in the sitemap. |

### B. The offer

| # | Item | Status | Evidence / next step |
|---|---|---|---|
| 6 | One-page VENOM Pilot sheet | **DONE / LIVE** | `/venom/pilot` has scope, 14-day timeline, deliverables, what is excluded, FAQ, the $3,500 NCP link, the B2B checkout link, and a scope-call CTA. Linked from `/pricing` and the VENOM store page. |
| 7 | Fulfillment checklist + intake queue | **DONE** | `docs/fulfillment/FULFILLMENT_CHECKLIST.md` covers every SKU, the NCP gap, response clocks, post-sale touches, and a pre-sale dry run. The intake endpoint is live at `/api/admin/intakes`. |
| 8 | Per-SKU taxability map | **DONE** | `billing_tax.SKU_TAXABILITY`: services 0%, SaaS/digital at the Iowa ZIP rate, unknown SKUs taxable. `calculate_totals(..., sku=...)` is wired into checkout and PayPal. Tax stays off until the permit lands (`SINCOR_TAX_ENABLED`). When tax is on, taxable SKUs are blocked from the USDC page (409 to `/checkout`) because x402 cannot collect a ZIP-level address; services still use either rail. |

### C. The close

| # | Item | Status | Evidence / next step |
|---|---|---|---|
| 9 | Warm-thread closing pass | **COURT** | Needs the CRM/lead bank and Court's send word. I will not invent records or send to addresses I cannot verify. |
| 10 | Three-touch VENOM sequence | **DONE** | `docs/sales/venom-pilot-3-touch.md`: three plain-text emails, reply-handling table, and a 20-minute scope-call script. Staged for Court's send word. |
| 11 | First launch wave | **COURT** | Blocked on D2 and the send list. The sequence and cap are ready. |
| 12 | First pilot closed + case study | **SALE** | Cannot be written before the first delivery. The page and fulfillment runbook are ready for it. |

### D. Site blockers

| # | Item | Status | Evidence / next step |
|---|---|---|---|
| 13 | Four nav 404s | **DONE / LIVE** | Crawl: 132/132 links 200. Bare `/platform`, `/economy`, `/defi`, `/tokens` now 302 to anchors. |
| 14 | VENOM page weight | **DONE / LIVE** | HTML is 61.9 KB, down from 11.6 MB (99.5% smaller). The 7.9 MB film is served from `/static/venom_brand.mp4` with `preload="metadata"`; poster and spider image are static files. The 11 MB of base64 parts was deleted. |
| 15 | Sitemap + analytics | **DONE / LIVE** | Sitemap now has 41 paths. A first-party, cookie-less beacon at `/api/px` records pageviews and `checkout_view` / `checkout_success` events; it respects Do Not Track. Test verifies the write. |

## What changed in the repo

- `templates/pricing.html` — 10 CTAs through `pay_url()`, USDC secondary link, VENOM Pilot banner.
- `templates/refunds.html`, `src/sincor2/mvp_blueprints/pages.py` — `/refunds`, `/venom/pilot`, four anchor redirects, sitemap additions, `/api/px`.
- `templates/venom_pilot.html` — the one-page Pilot sheet.
- `templates/venom.html`, `static/venom_brand.mp4`, `static/venom_poster.jpg`, `static/venom_spider.jpg` — inline base64 extracted; page weight cut 99.5%.
- `src/sincor2/billing_tax.py`, `src/sincor2/blueprints/checkout.py`, `src/sincor2/blueprints/paypal_buy.py` — SKU taxability and call sites.
- `src/sincor2/rail_routes.py`, `config/x402_pricing.yaml` — `venom_pilot` SKU at $3,500.
- `scripts/record_ncp_sale.py` — NCP ledger CLI.
- `docs/fulfillment/FULFILLMENT_CHECKLIST.md`, `docs/sales/venom-pilot-3-touch.md` — runbook and sequence.
- Tests: `tests/pytest/test_pricing_pay_links.py` (new), `test_checkout_gate.py` (service vs SaaS tax). 56 targeted tests pass (payment, tax, sitemap, pricing, new pages). The wider suite still has 32 collection errors from optional on-chain test dependencies (`solcx`, `web3`) that are not installed in this sandbox; those are pre-existing, not caused by this change.

## What only Court can do today

1. **Railway → the getsincor.com service → Variables:** set `PAYPAL_REST_API_ID` and `PAYPAL_REST_API_SECRET` from the **Live** PayPal app, and set `PAYPAL_ENV=live`. Do not paste them here. Then tell me "keys set" and I will run the live probe.
2. **Confirm the W-250 reference** (issue number or branch) so item 3 can be closed with a receipt.
3. **Answer D1 and D2 in one line each.** My recommendation is above: bind the homepage to `/status`, and 70/day governs.
4. **Give the send word for the warm-thread pass** and confirm which CRM export is authoritative. I will draft, but I will not send without your word.

## Bottom line

The buyer's path is now concrete: a real $3,500 offer with a scope, a timeline, a working PayPal link, a refund policy, and a fulfillment runbook. The only thing between that page and money is the PayPal REST key for the B2B checkout — and the NCP link already works without it. The checklist is approved, with the corrections above; the remaining open items are Court's decisions and the first sale, not more building.

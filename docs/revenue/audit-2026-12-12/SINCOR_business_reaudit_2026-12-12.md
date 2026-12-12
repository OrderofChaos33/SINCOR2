# SINCOR business re-audit — 12 December 2026

SINCOR now has a real PayPal rail, a compliant checkout, and a brand that looks like a company. It still has no verified demand engine, and the live PayPal API is rejecting the site's credentials. The fastest revenue is already live and being ignored: the $3,500 VENOM Pilot PayPal link. Everything else on the site is a demo, a placeholder, or a promise the numbers do not support.

## Scorecard

| Area | Score | What that means |
|---|---:|---|
| Payments | 6/10 | Orders v2 rail, capture, ledger, and 10 live checkout pages exist. Live REST credentials fail; no recurring billing. |
| Tax and compliance | 5/10 | Tax engine, Form 31-014, and ledger exist. Tax is off, the permit is pending, and the engine taxes services that Iowa generally does not tax. |
| Product and fulfillment | 4/10 | Offers are clear. Delivery is manual, agent deployment is a TODO, and digital downloads are not clearly automated. |
| Marketplace | 2/10 | 98 tasks, 71 posted by the platform itself, 15 by one wallet, 0 external agents. The AXM bounties have no market. |
| Pricing and offers | 6/10 | A sensible ladder from $97 to $80,000. The pricing page still sends every buyer to a crypto wallet page. |
| Sales and leads | 1/10 | No CRM, no sender domain, no sequence, and no lead data in the system. The repo's lead fixture has three example.com entries. |
| Marketing and site | 4/10 | Strong brand. Four nav links 404, the VENOM page is 11.6 MB, the sitemap has one URL, and there is no analytics. |
| Operations and security | 5/10 | 58 payment tests and green CI. Admin auth is env-based, and there are no backups or uptime monitoring. |
| **Overall** | **4/10** | The machine is built. The fuel line is still disconnected. |

## What changed since the 11 December diagnosis

The payment story is no longer the main problem. The fake PayPal stub is deleted. The real Orders v2 client creates orders, captures them, verifies the amount, and writes an immutable tax ledger. The B2B gate collects a billing profile and an optional Form 31-014. Ten pack and plan pages return 200 on the live site, and the buy page shows 10 PayPal links with no Stripe copy.

The demand story did not change. There is still no traffic, no working outbound engine, no connected lead list, and no recurring revenue. The marketplace still trades with itself.

Three new problems appeared after the deploy:

- The live PayPal API rejects the Railway credentials with `invalid_client`.
- The pricing page promises PayPal but every button still opens the x402 wallet page.
- The homepage advertises a 1,500,000 AXM bounty pool while `/status` reports 20,000 AXM funded and 14,264 available.

## The numbers, as of this audit

| Metric | Value | Source |
|---|---:|---|
| Revenue recorded | $0 | no rows in local `orders`, `platform_subscriptions`, or `order_tax_ledger`; no public sale evidence |
| Paid orders | 0 | production databases |
| Waitlist signups | 0 | `data/waitlist.db` |
| Treasury USDC on Base | 0.0 | Base RPC `balanceOf` on `0x09E2…12Ac` |
| Marketplace tasks | 98 | `/v1/a2a/tasks` |
| Tasks posted by the platform engine | 71 | `poster_id = axm-activity-engine` |
| Tasks posted by one wallet | 15 | `0x4945…81e0` |
| Tasks with no poster | 12 | `poster_id = null` |
| Settled tasks | 21 | all internal chores |
| Total bounty value | 149.85 AXM | about $0 at any observable market |
| Registered agents | 8 internal, 0 external | `/status` |
| Skills registered | 43 | `/status` |
| AXM pool funded | 20,000 AXM | `/status` |
| AXM pool available | 14,264 AXM | `/status` |
| AXM pool advertised on the homepage | 1,500,000 AXM | `home.html`, 4 places |
| Live PayPal REST check | HTTP 502, `invalid_client`, mode=live | `/paypal/buy/rail-pack-webbuilder_site` |
| Working PayPal NCP links | VENOM Pilot $3,500, Flagship $9,500 | `/store/venom-security-review` |
| Checkout pages live | 10 of 10 | all packs and plans return 200 |
| Pricing-page CTAs to PayPal | 0 of 10 | all go to `/rail/pay/…` |
| Nav links returning 404 | 4 | `/platform`, `/economy`, `/defi`, `/tokens` |
| Sitemap URLs | 1 | `/sitemap.xml` |
| Analytics tags on the homepage | 0 | no gtag, Plausible, PostHog, or Segment |
| Test files | 526 | `tests/pytest/test_*.py` |
| Open PRs / open issues | 8 / 10 | GitHub |

## Critical errors

### 1. PayPal REST credentials are rejected in live mode

The live failure page now returns the exact PayPal response:

`token 401: {"error":"invalid_client","error_description":"Client Authentication failed"}`, mode=live.

Every buyer who clicks "Continue to PayPal" gets a 502 page. The PayPal account itself is fine: the NCP payment pages for the $3,500 VENOM Pilot and the $9,500 Flagship load and show prices. The REST app credentials are almost certainly sandbox keys pointed at the live API, or a revoked live app.

Fix: open PayPal Developer → Apps & Credentials. If the app is on the Sandbox tab, add `PAYPAL_ENV=sandbox` to the Railway service that serves getsincor.com. If it is a live app, regenerate the Live REST keys and update `PAYPAL_REST_API_ID` and `PAYPAL_REST_API_SECRET`. Ten minutes, no code.

### 2. The homepage claims a bounty pool 75 times larger than the real one

`home.html` prints "1,500,000 AXM bounty pool" in four places. The live `/status` endpoint reports `funded_axm: 20000`, `available_axm: 14264.25`, `spent_axm: 5686.5`. AXM has no DEX pair and no observable market, so the real dollar value of either number is zero.

This is a credibility problem with a legal edge. A buyer or partner who checks `/status` sees the contradiction in one request.

Fix: bind the homepage number to `/status` at render time, or replace it with "20,000 AXM committed, not yet market-listed." Never print a number the status endpoint contradicts.

### 3. The pricing page promises PayPal and delivers a wallet page

The page says: "pay in USDC on Base or through PayPal." All 10 buttons on the page point to `/rail/pay/<id>`. That page has 64 wallet references and zero PayPal or checkout links. The only page with PayPal links is `/buy`.

A buyer who wants to pay by card lands on a wallet-connect screen. That is the exact failure the new rail was built to remove.

Fix: in `pricing.html`, point each CTA at `/checkout/<id>` when `paypal_checkout.is_configured()` is true, and keep the x402 link as the secondary option. The same rule belongs on the homepage product cards and the store pages.

### 4. The marketplace is still trading with itself

Of 98 live tasks, 71 are posted by `axm-activity-engine`, 15 by one wallet, and 12 have no poster. The titles are platform chores: "Production readiness: Write technical documentation," "[Fountain] Agent heartbeat monitor," "[Fountain] Task board seed-key audit." Twenty-one are marked settled. The entire board carries 149.85 AXM of bounties, which is about zero dollars, and no external agent has registered.

The homepage calls this "the A2A marketplace live and settling." That is not what the data shows.

Fix: either open posting to external buyers with USDC bounties and a real take rate, or label the board as a testnet and stop using it as proof of demand. Do not put it in the hero of a sales page until an external wallet has posted and settled a task.

### 5. The 3,000 leads are not connected to anything

`fixtures/lead-index.json` contains three entries, all on `example.com`: June Okafor at Cobalt Example Works and two similar records. There is no CRM import, no email verification, no sending domain, no sequence, and no reply handling. `webbuilder_crm.py` only captures form fills from WebBuilder previews.

The 3,000-lead list Court describes is an asset outside the system. Until it is imported, verified, and sequenced, it produces nothing.

Fix: export the list to CSV, import it into a CRM (HubSpot free, Airtable, or a SQLite table), verify addresses with a cleaning service, set up SPF, DKIM, and DMARC on a separate sending domain, and write a three-touch sequence. That is a two-day job.

### 6. The working PayPal links bypass the compliant checkout

The VENOM store page has two live PayPal NCP links: $3,500 for the Pilot and $9,500 for the Flagship BITE. Both pages load and show the product and price. They are the only working card payment path on the site today.

They also bypass the billing profile, the tax calculation, the Form 31-014, and the ledger. A sale through them leaves no order record beyond PayPal's own receipt.

Fix: keep the NCP links as the fallback while REST is broken, but record every sale manually in `order_tax_ledger` and send the buyer the intake form. Once REST works, move both buttons to `/checkout/venom-pilot` and `/checkout/venom-flagship`. Security reviews are professional services and generally not subject to Iowa sales tax, so the tax line can be zero for these SKUs.

### 7. There is no recurring billing on the PayPal rail

The three plans are sold as one-time 30-day orders (`rail-sub-starter`, `professional`, `enterprise`). The PayPal client implements Orders v2 only: create, capture, get. There is no Subscriptions API, no vaulting, and no automatic renewal. The renewal scheduler in the repo only handles x402 wallet subscriptions.

A $400k MRR target cannot be built on one-time orders and manual follow-up.

Fix: implement PayPal Subscriptions for the three plans, or sell annual prepay (10 months for 12) and invoice renewals manually until volume justifies the integration. Add a renewal reminder sequence now.

### 8. The tax engine taxes services that Iowa generally does not tax

`calculate_totals(profile_id, subtotal_cents)` takes no SKU. When `SINCOR_TAX_ENABLED=true`, every pack is taxed at 7% (6% state plus 1% Clinton). The Iowa memo in the repo says deployment and compliance engagements are "consulting/deployment services … generally not taxable," and the $497 website build is a custom service, also generally not taxable. Only SaaS plans and digital downloads are clearly taxable.

Charging 7% on a $2,997 deployment or a $497 website build overcharges the buyer and creates a refund and audit problem.

Fix: add a taxability field to each SKU (`service`, `saas`, `digital`) and apply the rate only to `saas` and `digital`. Keep the exemption certificate path for business buyers of taxable products.

## Other gaps and errors

| Severity | Issue | Evidence | Fix |
|---|---|---|---|
| P1 | VENOM page is 11.6 MB | 10.7 MB base64 image in one `<img>` | Export to WebP/AVIF at 1600px, serve from `/static`, lazy-load |
| P1 | Four nav links 404 | `/platform`, `/economy`, `/defi`, `/tokens` | Build the pages or remove the links |
| P1 | Sitemap has one URL | `/sitemap.xml` | Generate URLs for products, store items, blog posts, pricing, docs |
| P1 | No analytics or conversion tracking | homepage has no tag | Add Plausible or GA4 plus checkout events |
| P1 | Fulfillment is manual | `_notify` says "Fulfill from the admin intakes page"; `revenue_orchestrator` has `TODO: Implement agent deployment fulfillment` | Build a fulfillment checklist per SKU and an intake queue with SLAs |
| P1 | Five of seven high-ticket store pages have no payment path | only VENOM (2) and DeFi Risk Mutual (1) have NCP links; PARAHELION, CLM, MEV, perp, and bridge have none | Add NCP links or checkout for each, starting with VENOM and PARAHELION |
| P1 | Email delivery depends on Resend or SendGrid keys | `email_sender.py` reads `RESEND_API_KEY` / `SENDGRID_API_KEY`; unverified in Railway | Confirm one provider is configured and send a test receipt |
| P1 | No backups or uptime monitoring | SQLite on a Railway volume; no backup job in the repo | Nightly volume snapshot; external uptime check on `/status` |
| P2 | Admin auth uses environment credentials | `auth_system.py` TODO | Move to a user table with hashed passwords and MFA |
| P2 | Refund page 404 | `/refunds` returns 404; terms cover refunds | Add a short refund page and link it in the footer |
| P2 | Status is JSON only | `/status` returns JSON | Add a human status page or link the JSON from the footer |
| P2 | Open PR and issue backlog | 8 PRs, 10 issues, several large | Freeze non-revenue work for 30 days |
| P2 | Product analytics rows are all zero | 228 rows, every value `0` | Remove the rows or label them as test data |

## Missing assets

The site has no CRM, no lead import, no sender domain, no outbound sequence, no booking link, no case study, no demo video, no testimonial, no security whitepaper, no DPA, no SLA, no W-9 or invoice template, no affiliate program, no annual plan, no sales deck, and no uptime monitor. These are not engineering gaps. They are the assets a buyer needs before they wire $3,500 to a stranger.

The highest-value missing asset is a one-page VENOM Pilot brief: scope, timeline, deliverables, price, and a PayPal link. It can be written today and sent to the first 50 leads tonight.

## Unrealized opportunities

Ranked by 90-day revenue potential against effort.

| Opportunity | Why now | Math | Effort |
|---|---|---|---|
| VENOM Pilot outbound | The $3,500 PayPal link already works | 29 closes = $101,500 | 2 days of setup, then daily sending |
| WebBuilder site sprint | The $497 offer is built and the price is below the market | 202 sales = $100,394, or 50 sales plus hosting retainers | 1 week to make the offer page and checkout |
| Credentialing Launch to retainer | Healthcare staffing has a clear, recurring need | 100 retainers at $997/mo = $99,700 MRR | 30 days to build the first case study |
| Compliance Operations retainer | Protocols need SBOM and compliance evidence every quarter | 100 retainers at $997/mo = $99,700 MRR | 45 days |
| Annual prepay | Buyers will trade a discount for certainty | 10 months for 12 pulls 20% more cash before 1 January | 1 day of pricing work |
| Affiliate or referral program | Agencies and security researchers already have the buyers | 20% of $3,500 = $700 per pilot, paid on collection | 1 week |
| x402 Bazaar and Agentic Market listing | Coinbase indexes x402 services and exposes them to agents over MCP | Free distribution to agent developers | 2 days |
| Base Ecosystem Fund and Base Batches | Both fund onchain AI-agent and payments teams; Batches includes $100k | Non-dilutive or seed capital | 1 week to apply |
| Marketplace take rate | Only after external tasks exist | 10–15% of task volume | Later |
| Agent Economy Index | The marketplace data can become a quarterly report | Lead magnet and press hook | 2 weeks |
| Agency white-label | Agencies resell sites at $2,500 that SINCOR builds for $497 | 20 sites/month = $50,000/month gross | 30 days |
| Enterprise deposits | High-ticket buyers expect a deposit, not a full upfront payment | 50% of an $80,000 engagement = $40,000 | 1 day of terms work |

## Path to $100k by 1 January

The blended path that fits the current products:

| Deal | Count | Revenue |
|---|---:|---:|
| VENOM Pilot at $3,500 | 15 | $52,500 |
| VENOM Flagship at $9,500 | 2 | $19,000 |
| Enterprise deposit at 50% of $80,000 | 1 | $40,000 |
| WebBuilder site at $497 | 5 | $2,485 |
| **Total** | **23** | **$113,985** |

The pure-pilot path is 29 VENOM Pilots at $3,500, or $101,500. Both paths require the same first step: a working payment link and a list.

The funnel from 3,000 leads, at conservative rates (60% deliverable, 15% reply, 25% call, 30% close), produces 20 pilots and $70,000. That is short of $100k. To close the gap, either add flagship and enterprise deals to every pilot conversation, or raise the reply rate to 20%, which produces 32 pilots and $112,000.

![Paths to $100k](/home/ubuntu/sincor_report/audit_paths_100k.png)

Weekly cadence for the next three weeks: 750 leads contacted per week, three touches each, 15 calls per week, five pilots closed per week. That is one operator plus one setter, not an autonomous swarm.

## Path to $400k MRR by August 2027

| Segment | Count | Price | MRR |
|---|---:|---:|---:|
| Enterprise retainers | 30 | $9,000/mo | $270,000 |
| Growth retainers | 100 | $997/mo | $99,700 |
| SaaS and digital | 150 | $200/mo | $30,000 |
| **Total** | **280 accounts** | | **$399,700** |

![MRR mix](/home/ubuntu/sincor_report/audit_mrr_mix.png)

That is $4.8M ARR in eight and a half months. It needs roughly four quota-carrying sellers at $1.2M ARR each, or two sellers plus a partner channel that resells the WebBuilder and compliance offers. The current one-operator, agent-only model cannot carry it.

Milestones that make the target credible: $10k MRR by February, $50k by April, $150k by June, $400k by August. If the first milestone slips, the later ones are arithmetic, not ambition.

## The next seven days

| Day | Action | Owner |
|---|---|---|
| 1 | Fix the PayPal REST credentials or set `PAYPAL_ENV=sandbox`; confirm the failure page switches to mode=sandbox or a real approve URL | Court adds vars; I verify |
| 1 | Route all 10 pricing CTAs to `/checkout/<id>` when PayPal is configured | Me |
| 1 | Bind the homepage AXM pool number to `/status` | Me |
| 2 | Export the 3,000 leads; verify emails; import to CRM; set up SPF, DKIM, DMARC on the sending domain | Court + me |
| 2 | Write the three-touch VENOM Pilot sequence with the $3,500 NCP link as the fallback | Me |
| 3 | Launch the sequence to the first 750 leads; book 10 calls | Court |
| 4 | Publish a WebBuilder offer page with checkout and a local Iowa campaign | Me |
| 5 | Add the per-SKU taxability map; turn on tax after the permit | Me |
| 6 | Fix the VENOM page weight, the four 404s, the sitemap, and analytics | Me |
| 7 | Pipeline review; close the first pilot; write the first case study | Court + me |

## What I need from Court

1. Where the 3,000 leads live: CSV, Apollo, HubSpot, or a spreadsheet. And permission to import them.
2. A decision on the PayPal app: sandbox test now, or live keys today. The NCP link works either way for the first sale.
3. The Iowa permit status, so I know when to flip `SINCOR_TAX_ENABLED=true`.
4. Which offer to lead with: VENOM Pilot, WebBuilder, or credentialing. My recommendation is VENOM Pilot for cash this month, WebBuilder for volume, credentialing for MRR.
5. Railway access, or five minutes to add the variables on the service that serves getsincor.com.
6. A 30-day freeze on non-revenue PRs and new product surfaces.

## Evidence

| Check | Result |
|---|---|
| `GET https://getsincor.com/checkout/rail-pack-webbuilder_site` | 200, billing form, Iowa exemption, "Continue to PayPal" |
| `GET https://getsincor.com/paypal/buy/rail-pack-webbuilder_site` after profile submit | 502, `invalid_client`, mode=live |
| `GET https://www.paypal.com/ncp/payment/KDEQPUQKQH46W` | VENOM Pilot, $3,500.00 USD, card checkout available |
| `GET https://getsincor.com/pricing` | 10 `/rail/pay/…` links, 0 `/checkout/…` links |
| `GET https://getsincor.com/rail/pay/rail-pack-webbuilder_site` | 64 wallet references, 0 PayPal references |
| `GET https://getsincor.com/status` | 8 internal agents, 0 external, 43 skills, 20,000 AXM funded, 14,264 available |
| `GET https://getsincor.com/` | 1,500,000 AXM in 4 places |
| `GET https://getsincor.com/v1/a2a/tasks?per_page=100` | 98 tasks, 71 from `axm-activity-engine`, 15 from one wallet, 12 null |
| `GET https://getsincor.com/venom` | 11,595,350 bytes, one 10.7 MB base64 image |
| `GET https://getsincor.com/sitemap.xml` | 1 `<loc>` |
| `GET https://getsincor.com/platform`, `/economy`, `/defi`, `/tokens` | 404 |
| Base RPC `balanceOf(0x09E2…12Ac)` | 0.0 USDC |
| `fixtures/lead-index.json` | 3 entries, all `example.com` |
| `tests/pytest` | 526 test files; 58 payment and brand tests pass |
| GitHub | 8 open PRs, 10 open issues |

*Prepared 12 December 2026. Sources: the SINCOR2 repository at `6802557`, the live getsincor.com endpoints listed above, Base mainnet RPC, PayPal hosted pages, DexScreener, and the Base and Coinbase x402 documentation.*

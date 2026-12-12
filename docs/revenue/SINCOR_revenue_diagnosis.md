# Why SINCOR can't make money

*Diagnosis of getsincor.com, the SINCOR2 repository, and the live Base deployment. 11 December 2026.*

SINCOR has no path from stranger to paid customer. The code works, the site is up, and the payment rail is real — but nobody is sending traffic, the checkout cannot take a card, and a buyer who pays does not receive a usable product. The marketplace that is supposed to prove demand is trading with itself.

You already know revenue is zero. This report is about the machine that is supposed to produce it, why each stage is broken, and what to fix first.

## The chain, in order

**1. Nobody is selling.** The last recorded KPI file (1 September) shows `sent: 0`, `checkout_clicks: 0`, `realized_tx_hash: null`. The outreach engine returns `sent: 0` without a Resend key, a Yelp key, and a postal address. Issue #207, opened on 1 September to fix conversion, is still open. The last month of commits is OFAC refreshes, share images, and agent-card views.

**2. A buyer who arrives cannot pay.** There are four payment stories on the site. The homepage says the plans are free. `/buy` says PayPal on every button, but every button opens a USDC wallet page. `/pricing` says "no card checkout." The WebBuilder page says "pay in SINC," a token shut down on 7 December. The PayPal endpoint was a stub that returned a fake order ID; the real Orders v2 rail is written and sitting in PR #820, waiting on two Railway variables and a deploy. The Stripe endpoint is not mounted on the live app — it returns 404. The only working rail is x402 USDC, which requires a wallet, a signed message, a manual transfer, and a pasted transaction hash.

**3. A buyer who pays gets nothing usable.** Signup stores an email and redirects to pricing. No account, no agent, no product. A paid pack constructs an in-memory agent object, records a receipt, and stops; the agent's `execute(task)` method is never called. The customer dashboard needs a login, and password login is disabled. The subscription is bound to a wallet, not an account.

**4. The marketplace proves nothing.** Of 253 tasks, 215 were posted by the platform's own `axm-activity-engine`, 26 by one wallet, 12 unattributed. The 56 "settled" tasks are internal development chores. AXM and SINC have zero DEX pairs, so the 1.5M AXM bounty pool is worth $0 and no external agent has a reason to bid.

**5. There is no distribution.** No analytics on the site. One GitHub star. The founder's X account has 2–6 followers. The only external listings are A2A directories read by other agent developers, not buyers. Three thousand leads are a list, not a channel: no sending domain, no warmed inbox, no verified addresses, no sequence, no one answering replies.

**6. The site sells a category, not an outcome.** "The agent economy needed a referee" is a statement about a market that barely has buyers. A dental office or an agency owner needs more booked jobs, fewer missed calls, and a site that ranks. The one offer they would understand — a website built in 48 hours for $497 — is buried on a page that tells them to pay in a dead token.

That is the whole failure. Not a missing feature. A missing path from attention to cash.

## The one fix that matters this week

Put a card checkout on the $497 website offer and put that offer above the fold.

The code for Stripe already exists (`src/sincor2/stripe_checkout.py`, `stripe_routes.py`). It needs `STRIPE_SECRET_KEY` in Railway and a link from the buy page. That is an afternoon, not a rebuild. Keep x402 for crypto-native buyers. The real PayPal rail is no longer a research task: PR #820 implements Orders v2 (server-side prices, capture, amount check, idempotent record) and hides itself until `PAYPAL_REST_API_ID` and `PAYPAL_REST_API_SECRET` are set in Railway. Deploy it and the PayPal buttons on `/buy` start working. Remove "pay in SINC" entirely.

## The 20-day path to $100k

The wedge is the only deliverable that is close to working: **a custom business website, built and live in 48 hours, for $497**, with a **$297/month AI front desk** (missed-call text-back, lead follow-up, review requests).

| Offer | Price | Buyer | Why they say yes |
|---|---|---|---|
| Website sprint | $497 | Local service business with no site or a bad one | They see it before they pay; below the ~$1,240 median |
| AI front desk | $297/month | Same business | One recovered job pays the month |
| Agency deployment | $50,000 | Agency already selling sites to local businesses | 20 sites/month at $2,500 resale is $50k/month of revenue |
| Healthcare pilot | $25,000 | Billing group or dental group | One recovered claim batch covers the pilot |

The flagship is the agency deal. Pick five agencies, build three spec sites for three of their actual clients through the WebBuilder pipeline, and send the owner a three-minute video. The close is $25,000 to start and $25,000 on delivery of the first ten sites.

![One credible way to $100k in 20 days](/home/ubuntu/sincor_report/path_to_100k.png)

| Week | Work | Target |
|---|---|---|
| Days 1–3 | Stripe live, one price table, one CTA above the fold, analytics, booking link | Checkout works by card |
| Days 4–7 | Rebuild Clinton Auto Detailing as the case study; build 30 preview sites for the warmest leads; demo video | Proof asset ready |
| Days 8–14 | 100 personalized emails a day with live preview links; 20 calls a week; five agency conversations | 10–15 sites, 5 subscriptions |
| Days 15–20 | Close the agency deal and the healthcare pilot; invoice through Stripe | $50k + $25k + $25k |

The base case is $99,880: one agency at $50k, one pilot at $25k, 30 sites at $497, ten subscriptions at $997. It requires about 40 substantive conversations in 20 days — two a day — and a 10% close rate on warm conversations. Cold email alone at the 1–2% market reply rate will not produce that. The preview site is what raises the reply rate, because the email contains the product.

If you cannot clear two hours a day for calls, the honest target is $30–40k, and the $100k moves to 31 January.

## The $400k MRR path

$400,000 MRR is 400 customers at $997, or 40 agency or enterprise accounts at $10,000, or a mix: 250 direct at $997 ($249k), 30 healthcare at $3,000 ($90k), 10 agencies at $6,000 ($60k).

From 1 February to 31 August is seven months. That mix needs about 57 net new customers a month, with churn under 2%. At a 25% close rate, that is 228 demos a month, about 11 a working day.

| Date | Customers | MRR | What must be true |
|---|---|---|---|
| 31 Jan 2027 | 10 | $10,000 | Stripe live, case studies, churn measured |
| 31 Mar 2027 | 50 | $50,000 | Two closers, agency program launched, 5 agencies |
| 31 May 2027 | 150 | $150,000 | Self-serve onboarding, 15 agencies, 10 healthcare accounts |
| 31 Jul 2027 | 275 | $275,000 | 30 agencies, 20 healthcare accounts, churn under 3% |
| 31 Aug 2027 | 400 | $400,000 | All three engines at run rate |

The plan fails if any one of these is missing: card billing with automatic renewal, a product the customer can use without you, a delivery process that does not depend on you, and a sales team hired before the revenue arrives.

At $997 average, a 12-month customer is worth about $12,000. A $3,000 CAC leaves a 4:1 return and supports a sales team. Cold email plus preview sites can hit that CAC. Paid ads probably cannot.

## The ten fixes, in order

1. **Stripe Checkout and subscriptions.** Add `STRIPE_SECRET_KEY` to Railway and link the buy page to the existing Stripe route. Card first, PayPal second, USDC third. Without auto-renew there is no MRR.
2. **One payment story.** Deploy PR #820 so every PayPal button opens PayPal and every USDC button opens the wallet page, from one price table. Delete "pay in SINC." `templates/buy.html`, `templates/home.html`, `templates/vertical_webbuilder.html`.
3. **Sell the $497 site above the fold.** Replace the "referee for the agent economy" hero with the offer, price, three proofs, and a working Buy button. Move A2A material to `/developers`.
4. **Make signup real or stop calling it a signup.** Magic-link login, then checkout, then onboarding. If it is a service, say "Book a call." `src/sincor2/mvp_blueprints/ops.py`, `templates/signup.html`.
5. **Deliver something on payment.** Create a project record, send the intake link, show a status page, notify the owner. Do not claim instant agent deployment. `src/sincor2/rail_routes.py`.
6. **Analytics and funnel events.** Visit, pricing view, checkout start, payment, activation. Without this every decision is guesswork.
7. **Remove the token from the sales pages.** Price in USD. Keep AXM for agent settlement only, and only after liquidity. Delete the "$0.15 floor / $150M FDV" line from `CANONICAL_ADDRESSES.md`; SINC no longer trades.
8. **Label or stop the synthetic marketplace activity.** Showing self-posted tasks as "settling now" loses the technical buyers you want. Show external tasks only, or label the board as a demo.
9. **A booking link on every page.** "Talk to sales" must open a calendar, not a payment page. `templates/home.html` currently sends it to `/buy?plan=enterprise`.
10. **A sending stack that can actually send.** Separate sending domain, SPF/DKIM/DMARC, verified addresses, postal address, unsubscribe, three-touch sequence. The current engine guesses emails and will burn the domain.

## Stop doing these

The 26 DeFi products (nothing live, nothing audited), KYA multi-chain, SINAX, new tokens, daily OFAC refreshes, and share images while the checkout cannot take a card. Free genesis positioning tells buyers the product is not worth paying for. Public claims that are not true — "no templates" for a 189-line template renderer, "settling now" for self-posted tasks, "deploy your team today" for an email form — cost more trust than they buy.

## What I need from you

1. **Where do the 3,000 leads live?** CSV, sheet, CRM, database? I could not find them in the repo.
2. **Stripe secret key.** The Stripe code is built; it is one env var and one link away from working. PayPal no longer needs a decision — PR #820 is built; it needs `PAYPAL_REST_API_ID` and `PAYPAL_REST_API_SECRET` in Railway and a deploy.
3. **Two hours a day for calls, for 20 days.**
4. **Permission to change the homepage, pricing page, and checkout.**
5. **A decision on the wedge.** I recommend WebBuilder plus the agency channel. If you want healthcare first, the plan changes.

## Evidence

| Surface | Finding |
|---|---|
| Treasury `0x09E289…12Ac` | 0.00 USDC, 0.000154 ETH, nonce 382 |
| USDC inflows, last 3.5M blocks (~80 days) | 0, current and legacy treasury |
| AXM / SINC DEX pairs | 0 |
| Marketplace tasks | 253 total: 215 self-posted, 26 one wallet, 12 unattributed; 158 expired, 56 settled, 26 open, 13 auction |
| Activity feed | 8 agents, 61 auctions/hour, 13 settled of 50 closed, 0.39572 AXM fees |
| Repo | 2,321 files, 1,965 commits, 565 test files, 1 star, 0 forks |
| Conversion KPI, 1 Sept | `sent: 0`, `checkout_clicks: 0`, `realized_tx_hash: null` |
| WebBuilder projects | 0 (`{"projects": []}`) |
| Analytics | None on the site |
| Login | Password disabled; Google OAuth only |
| Stripe | Route returns 404 on the live app |
| PayPal | Live endpoint is a fabricated order ID and a non-working URL; real Orders v2 rail in PR #820, pending credentials and deploy |

![Marketplace reality: 215 of 253 tasks are posted by the platform's own activity engine](/home/ubuntu/sincor_report/marketplace_reality.png)

## Sources

- Cold email reply benchmarks: [TomorrowLab 2026](https://www.tomorrowlab.digital/blog-posts/b2b-cold-email-benchmark-2026) (2.3% across 1.04M emails), [Boomerang 2026](https://www.getboomerang.ai/glossaries/cold-email-reply-rate-benchmarks-2026) (0.45% across 7.5M emails).
- White-label AI agent platforms: [Totalum 2026](https://www.totalum.app/blog/white-label-ai-agent-2026) ($99–$499/month).
- AI automation agency pricing: [Taskip 2026](https://taskip.net/ai-automation-agency-pricing/) ($500–$20,000+ setup).
- Local website pricing: [Mountwell 2026](https://mountwell.marketing/well-said/what-does-a-website-cost/) (median start ~$1,240), [Turn Media 2026](https://turnxmedia.com/blog/how-much-does-a-business-website-cost-in-2026) ($1,500–$20,000+).

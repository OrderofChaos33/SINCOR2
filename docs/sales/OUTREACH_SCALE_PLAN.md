# Outreach Scale Plan: 1,000 to 2,000 per day without burning a domain

**Owner:** Court Jansma. **Status:** plan plus implemented guardrails (2026-12-24).
**Goal:** $400 MRR as fast as safely possible. Recurring offers that count toward MRR: Starter platform $297/mo, Monthly Intelligence $149/mo, ANTIVENOM Roving Sentinel $497/mo. One-off offers that pay cash but not MRR: $497 VENOM Payment Security Review, $3,500 Pilot.

## The hard truth about volume

Volume alone will not produce $400 MRR this week, and 1,000 to 2,000 per day is not possible on one domain. Realistic cold-email reply rates for personalized B2B copy run 0.5% to 2%, and replies turn into meetings or checkouts at a small fraction of that. At 1,000 sends per day, that is roughly 5 to 20 replies per day, which is enough to fill the pipeline if replies are answered within minutes. The math to $400 MRR:

| Mix | Count | MRR |
|---|---|---|
| Starter $297/mo | 1 | $297 |
| Monthly Intelligence $149/mo | 1 | $149 |
| **Total** | **2 paying accounts** | **$446/mo** |

Or two Starter accounts ($594/mo). Every cold reply should therefore be steered to one of the recurring offers, and the $497 review is the fast cash path for buyers who want to start small (it also converts to the $3,500 Pilot, then to PARAHELION).

## Why one domain cannot carry 1,000/day

- getsincor.com sends transactional mail, the CEO dashboard, BIQ partner mail and support. If cold volume raises its complaint rate above 0.1% (Google's and Microsoft's published threshold), transactional mail starts landing in spam too. That breaks the money paths.
- Therefore the send guard (`src/sincor2/send_guard.py`) refuses every cold send without a secondary mailbox, and never sends cold from getsincor.com. Warm replies on existing threads still go from court@getsincor.com.

## Sending architecture

| Layer | What | Rule |
|---|---|---|
| Cold identities | Secondary domains, 2 to 3 mailboxes each | Never getsincor.com |
| Mailbox cap | Warm-up ramp: day 1 to 14 = 10, 20, 30, 40, 60, 80, 100, 150, 200, 250, 300, 350, 400, 500; then steady 40/day per mailbox | `WARMUP_SCHEDULE`, `OUTREACH_PER_MAILBOX_STEADY` |
| Global ceiling | 1,000 to 2,000/day total across all lanes | `OUTREACH_DAILY_LIMIT` |
| Per-recipient-domain cap | 3 per day | `OUTREACH_PER_DOMAIN_DAILY_LIMIT` |
| Send window | Mon to Fri 09:00 to 17:00 America/Chicago | `OUTREACH_SEND_WINDOW`, `OUTREACH_WINDOW_DAYS` |
| Pacing | Random 45 to 135 second gap between sends | `OUTREACH_MIN_GAP_SECONDS` |
| Health pause | Auto-pause 24h if bounces > 3% or complaints > 0.1% over the last 500 sends; any complaint in the first 100 sends pauses immediately | `OUTREACH_BOUNCE_PAUSE_PCT`, `OUTREACH_COMPLAINT_PAUSE_PCT` |
| Webhook | Resend `email.bounced` / `email.complained` feed the health meter; hard bounces and complaints are suppressed automatically | `POST /webhooks/resend`, `RESEND_WEBHOOK_SECRET` |
| Copy gate | Every cold send: no placeholders, no em dashes, zero humanizer flags, real hook | `send_guard.personalization_issues` |
| Sequence | Touch 1 (day 0), Touch 2 proof drop (day 3, threaded), Touch 3 pilot CTA (day 6, threaded). Stops on any reply. Never to BIQ. | `OutreachEngine._followup_candidates` |
| Proof link | Touch 2 links https://getsincor.com/proofs (live verified numbers, read from production at page load) | `blueprints/proofs.py` |
| Replies | `sales_reply_responder` polls every 2 minutes; target under 5 minutes once Zoho IMAP is on | `REPLY_RESPONDER_ENABLED` |

## Volume ramp to 1,000 to 2,000/day

| Week | Mailboxes (steady 40/day) | Max cold/day | Notes |
|---|---|---|---|
| 1 | 4 (2 domains) | 40 to 60 | Ramp limits dominate. Watch bounce and complaint rates daily. |
| 2 | 8 (3 to 4 domains) | 160 to 300 | Add domains as week 1 mailboxes hit steady cap. |
| 3 | 16 (5 to 6 domains) | 320 to 640 | Spintax-free, per-lead hooks. Re-check DNS. |
| 4 | 30 to 50 (10 to 17 domains) | 1,000 to 2,000 | Set `OUTREACH_DAILY_LIMIT` to the target. |

Enforce by env: `OUTREACH_SENDING_MAILBOXES=court@domainA.com,sales@domainA.com,...` (comma list). `OUTREACH_DAILY_LIMIT` caps the total; the ramp caps each mailbox. Reply-to is always court@getsincor.com so replies land in the monitored inbox (`OUTREACH_REPLY_TO`).

## Domain checklist (Court purchases)

Brand variants and non-competing names, not lookalikes of big brands: for example `sincorops.com`, `getsincorhq.com`, `sincor-sales.com`, `sincordesk.com`, `sincorpartners.com`. Each domain needs:

1. Resend: add the domain, verify SPF, DKIM and MX records exactly as Resend shows.
2. DMARC: start at `v=DMARC1; p=none; rua=mailto:dmarc@getsincor.com`, move to `p=quarantine` after 2 weeks clean.
3. 2 to 3 mailboxes per domain, real display name (Court Jansma), plain-text style emails, no tracking pixels.
4. Register each mailbox in the guard by listing it in `OUTREACH_SENDING_MAILBOXES`. The ramp clock starts the first time the mailbox is used.

## What this does not do

It does not guarantee sales, and it will not reach $400 MRR from a cold list alone in one week. The fastest MRR path stays the same: answer every reply within minutes, push replies to the recurring offers above, and use the $497 review as the low-friction entry. The guard makes volume safe; the replies make it pay.

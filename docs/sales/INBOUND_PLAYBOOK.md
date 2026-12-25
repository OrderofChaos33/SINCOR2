# SINCOR inbound playbook

How SINCOR answers cold outreach replies. The rules come from Court's
2026-12-25 directives and the Heyyyyy video methods
(`audit/heyyyyy_outreach_methods.md`, timestamps below).

## 1. Ask "what do I know about this?" first (video 08:48)

Before drafting any reply, the responder loads three tiers and passes them to the model as context:

| Tier | Source | What it holds |
|---|---|---|
| Lead record | Postgres `leads` | name, org, what they do (hook), stage, source, ICP score |
| LOGBOOK | `lead_log` (sales_lessons) | every cold send, each reply we sent, each message they sent, newest last |
| LESSONS | `lessons` scope `outreach` | why-based feedback from Court on past replies, ranked by weight |

`sales_playbook.before_you_reply()` builds this block. If nothing is known it says
"Unknown lead: first contact, keep it short." The reply must use what we already know
(for example, do not re-introduce the offer if we already sent it).

## 2. One thread per task (video 08:10)

Each IMAP poll handles one message in its own thread (In-Reply-To / References kept).
One inbox, one responder, one job: `sales_reply_responder`. Target: answered in under 5
minutes during production polling.

## 3. Intent, then strategy

`sales_playbook.classify()` assigns one intent per message. The first rule to match wins,
and opt-out rules run first.

| Intent | Auto-reply | What the reply does |
|---|---|---|
| unsubscribe | no reply | suppressed in `email_suppressions`, lead closed |
| not_interested | yes, one line | thank them, close the loop, no pitch |
| already_covered | yes | respect it, offer the review only if relevant |
| pricing | yes | exact price + what it covers + link, no call needed |
| book_call | yes | propose two times |
| refer_other | yes | ask who to talk to, short |
| timing_later | yes | agree on when, no pressure |
| what_is_this | yes | one sentence who we are, one question back |
| skeptic | yes | one verifiable proof point, no hype |
| security_detail | yes | only catalog facts, link the detail |
| interested | yes | next step + link |
| question / other | yes | answer the actual question, one next step |
| **refund_or_legal** | **no: Court** | refunds, invoices, contracts, MSAs, legal terms |

## 4. Needs a human yes (video 06:01 to 06:56)

Court's rules, applied as "observe, correct, then trust":

- **Money decisions:** refunds, invoices, discounts, custom pricing, and any number that is
  not in the FACT_CATALOG. The responder parks these as `needs_human`. They show in the
  CEO app under "Waiting on you".
- **Outside commitments:** contracts, MSAs, NDAs, DPAs, purchase orders, anything legal.
  Also `needs_human`.
- **Outbound cold email:** stays behind the approved-recipient list and the warm-up cap.
  Removing that gate is a human decision, one gate at a time.
- **Jeremy Green / BIQ:** blocklisted. No automatic outbound to BIQ. Court handles that thread.

## 5. Quality gate before send

Every draft runs through the humanizer flags and the quality flags:

1. It must share at least one content word with their message when they wrote a real sentence.
2. It stays short (160 words or fewer, not one-word).
3. It has no template artifacts.
4. Every number in it appears in the FACT_CATALOG.
5. It does not repeat itself.
6. It signs off as Court.

If a draft fails, the responder regenerates it once, with the reasons attached. A second
failure parks the draft as `needs_human`. Feedback states **why** and the principle (video
07:18), not just "do it again".

Expectation from the video (07:37 to 07:49): a first attempt is passable and the
twentieth is better than a human. The LESSONS tier is how that compounding happens.

## 6. Success metrics per intent (video 13:24)

The outreach department owns one number: **positive replies per 7 days**.
Positive = pricing, interested, book_call, security_detail or refer_other.

`outreach_metrics.summary()` reports `positive_replies_7d` and `by_intent`. The goal
path is positive replies, then checkout links opened, then paid. These are the CEO app
funnel KPIs.

## 7. Facts only

Offer facts come from the FACT_CATALOG:
- Venom Review: $497, 4 hours, one flow, getsincor.com/venom/review
- Pilot: getsincor.com/pilot

Nothing else may be quoted as price or scope.

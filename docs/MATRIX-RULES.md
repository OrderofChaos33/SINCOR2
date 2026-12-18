# THE MATRIX — Canonical Rules

**What this is:** the governing rules for SINCOR's multi-tiered CRM outreach system ("the Matrix"): the touch lifecycle, the priority scoring model, the capacity allocation logic, and the operating invariants that keep every lead moving and no lead orphaned.

**Persistence by design:** these rules live OUTSIDE agent memory. Canonical homes: this file at `~/workspace/org/MATRIX-RULES.md` and in the SINCOR2 GitHub repository at `docs/MATRIX-RULES.md` on main. Any fresh agent with zero memory must be able to run the Matrix from this file alone. If this file and an agent's memory ever disagree, this file wins.

**Tamper evidence, stated plainly:** GitHub makes this file tamper-EVIDENT, not tamper-proof — the full commit history means any change appears as a visible new commit. The signed SHA-256 hash in SINCOR's attestation transparency log, anchored on-chain, is what makes changes provable. Both steps are listed in the send plan's persistence section.

**Status:** rules as directed by Court, 2026-12-18. The Matrix plan sends nothing and wires nothing until Court says go.

---

## 1. Lanes and capacity (the fixed frame)

- Total send ceiling: **95/day on Resend**. No plan may assume more.
- **Warm lane: 70/day** from court@getsincor.com — follow-up touches (Touch 2–7 and re-engagement) for leads already contacted.
- **Cold lane: 25/day** from trysincor.com — Touch 1s to new leads only.
- Warm dues always take priority over new cold work. Existing warm dues already in the CRM are never displaced by a new vertical's follow-ups (see §7 for the one flagged decision).
- Postal/VPS is a separate future lane. Until it is live and Court moves volume to it, it changes nothing in these rules.

## 2. Touch lifecycle

Every lead in an active sequence follows the same cadence, counted from its own last actual touch:

| Touch | Day offset from previous touch basis | Notes |
|---|---|---|
| Touch 1 | Day 0 | Personalized or not sent. No price, no pitch, no link. One specific observation about the prospect plus one question. |
| Touch 2 | Day 2 | Same thread. |
| Touch 3 | Day 5 | Same thread. **Technique switch after this touch.** |
| Touch 4 | Day 9 | New technique. |
| Touch 5 | Day 14 | |
| Touch 6 | Day 21 | **Technique switch at this touch.** |
| Touch 7 | Day 28 | Breakup touch. |

Hard lifecycle rules:

1. **Next touch is always scheduled from the last touch actually sent** — never from the originally planned date. A delayed touch pushes its own chain out; chains never compress to "catch up."
2. **Stop on any reply.** A reply at any touch ends the scheduled sequence immediately (see §5 overrides).
3. After Touch 7 with no reply: **90-day break**, then a **3-touch re-engagement burst** (same Day 0/2/5 spacing, new angle), then **cold storage**. Cold storage is a state, not a deletion.
4. **Declines and opt-outs never recycle.** They leave every queue permanently, including scoring queues.
5. A send is only a send when it is logged, at the moment it goes out, to BOTH `~/workspace/crm/reply-outcomes.jsonl` AND `~/workspace/goals/make-money/hidden_files/sent-log.jsonl`, with the provider message id.

## 3. The no-orphan-action invariant (hard rule)

**Every action that touches the outside creates its follow-up action at the moment it goes out.** Every email sent, at any touch, writes onto the lead's record, in the same action:

- `next_touch_number` (or the terminal state that replaces it: replied, declined, opted out, breakup-complete, cold storage),
- `next_touch_date` (computed from the send date under §2),
- `next_touch_lane` (warm, or none for terminal states).

No lead that has been contacted is ever left sitting with no next action on its record. "Sent and forgotten" is a rule violation, not an oversight.

**The check that enforces it — daily reconciliation:** before each day's send run, reconcile the send logs against lead records. Any lead with a logged send and no `next_touch_*` fields (and no terminal state) is an **orphan**: it is flagged at the top of that day's queue, its next touch is scheduled from its last send date before any new Touch 1 is chosen, and the orphan count is reported with the day's run. Orphan count target: zero, every day.

## 4. Priority scoring

The score exists to decide, under scarce capacity, **who gets served first today**. It is displayed on every lead's corner tab (§8) and recomputed per §9.

### 4.1 Ordering principle (Court's order, explicit)

1. **URGENCY first** — the most urgent item wins.
2. **IMPORTANCE / VALUE second** — only from data already on record (§4.4).
3. **FIT as the tiebreaker layer underneath** — fit score and segment value break ties and order fresh Touch 1s.

No total, however high, outranks an override (§5). Overrides sit above the score entirely.

### 4.2 Score formula (0–100, higher = serve first)

`priority_score = U (urgency, 0–60) + I (importance/value, 0–25) + F (fit, 0–15)`

**U — Urgency (0–60).** Exactly one primary basis applies, plus at most one window bonus:

| Basis | Points |
|---|---|
| Reply / hand-raise waiting for an answer | 60 (and it is an override, §5 — it does not wait for a batch) |
| Follow-up, Touch 7 due or overdue (breakup-imminent) | base 52 |
| Follow-up, Touch 6 | base 44 |
| Follow-up, Touch 5 | base 36 |
| Follow-up, Touch 4 | base 30 |
| Follow-up, Touch 3 | base 24 |
| Follow-up, Touch 2 | base 18 |
| Overdue addition | +2 per full day past the scheduled date, with U capped at 59 for non-reply items (a reply always wins) |
| Going cold: last touch 21+ days ago, no reply, chain still active | +4 |
| New Touch 1, never contacted | 5 |
| Time-sensitive window bonus (a dated window on the record: a slot deadline, a prospect-stated date, a program close) | +8 if the window closes within 7 days; +12 if within 48 hours. Only from a fact on the record — never assumed. |

**I — Importance / Value (0–25).** Only components supported by data already on the lead's record (§4.4). Anything not on record scores 0 for that component — neutral, never estimated.

| Component | Points | Source on record |
|---|---|---|
| Decision-maker seniority: founder / CEO | 10 | Title in the bank hook |
| Seniority: other C-level / VP | 6 | Title in the bank hook |
| Seniority: other named decision role (Head, Director, President, owner) | 3 | Title in the bank hook |
| Funding signal (a raise / funding round named in the hook or its source) | 6 | Hook / source URL |
| Live-product signal (product live with named customers, corridors, or partnerships in the hook) | 4 | Hook |
| Strategic segment weight is NOT here — it lives in F, so value is never double-counted. | — | — |

**F — Fit (0–15), the tiebreaker layer:**

| Component | Points |
|---|---|
| Fit score, normalized: `fit_score / 26 × 10`, rounded to the nearest whole point (fit 26 → 10; fit 3 → 1) | 0–10 |
| Segment bonus — settlement-escrow | 5 |
| Segment bonus — agent-payments | 5 |
| Segment bonus — spend-controls-wallets | 3 |
| Segment bonus — payouts-treasury | 3 |
| Segment bonus — cards-issuing | 2 |
| Segment bonus — cross-border | 2 |
| Segment bonus — billing-commerce | 1 |
| Segment bonus — generic-fintech | 0 |

### 4.3 Priority tiers (the score sorts inside tiers; tiers decide the order)

| Tier | Who is in it | How it is served |
|---|---|---|
| **P0 — Override** | Any reply / hand-raise waiting | Immediately, 5-minute SLA (§5). Outside batch planning. |
| **P1 — Overdue follow-ups** | Follow-ups 1+ days past their scheduled date | Warm lane, first, sorted by score |
| **P2 — Due today** | Follow-ups scheduled today; window-bonus items | Warm lane, after P1, sorted by score |
| **P3 — New Touch 1s** | Never-contacted leads | Cold lane, sorted by score (which for fresh leads is effectively I + F, i.e. value and fit rank) |
| **P4 — Dormant** | Not yet due | Scored and shown on the tab, not in today's queue |

### 4.4 Honesty rule for importance/value (non-negotiable)

- Importance/value is scored **only** from data already on the record. Court's own caveat stands: we may not be able to scope every lead down to a reliable value number, and the model must not pretend otherwise.
- Where a component's data does not exist for a lead, that component is **unknown = 0 points, neutral**. It is never invented, never pattern-guessed, never inferred from an email address or a company name.
- Every score carries a **confidence marker**: `FULL` (seniority and at least one org signal on record), `PARTIAL` (one of the two), or `THIN` (neither — score rests on urgency + fit only). The corner tab shows the marker (§8). A thin-data score must never look as solid as a full-data one.
- Enrichment that would make I reliable is **curation work** (see §6). It never delays a high-urgency item: P0 and P1 items are served on the score they have.

### 4.5 Worked examples (real rows from the FinTech-payments top 200)

1. **Kahlil Lalji — Natural** (rank 1, agent-payments, fit 26; hook: "Co-founder and CEO…", source is the company's seed-round post). As a fresh Touch 1: U 5 + I 20 (founder/CEO 10 + funding signal 6 + live product 4) + F 15 (fit 10 + segment 5) = **40, P3, confidence FULL**. Tab: `40 · P3 · Touch 1 ready · fit 26 · FULL`.
2. **Marcus Börner — OptioPay** (rank 2, settlement-escrow, fit 16; hook: "CEO & founder…"). Fresh Touch 1: U 5 + I 14 (founder/CEO 10 + live product 4; no funding signal on record, 0) + F 11 (fit 6 + segment 5) = **30, P3, PARTIAL**.
3. **Gagan Kochar — Crunchfish** (rank 50, settlement-escrow, fit 7; hook: "Head of Business Development India…"). Suppose his Touch 4 falls due and runs 3 days overdue: U = 30 + (3 × 2) = 36; I = 3 (Head = named decision role) + 4 (live product) = 7; F = 3 (fit 3) + 5 = 8. Total **51, P1**. Tab: `51 · P1 · Touch 4, 3 days overdue · PARTIAL`. Note what the model does: a mid-bank lead with a live overdue touch outranks every fresh Touch 1 — urgency beats fit, by design.
4. **Raitis Kaucis — Orec Pte Ltd** (rank 200, spend-controls-wallets, fit 3; hook names a contact, no title, no funding or product signal). Fresh Touch 1: U 5 + I 0 (all unknown, neutral) + F 4 (fit 1 + segment 3) = **9, P3, THIN**. Tab: `9 · P3 · Touch 1 ready · THIN (urgency + fit only)`. He still sends — in rank order, in the last cold batch — but nobody mistakes his 9 for a measured value judgment.

## 5. Priority overrides (above the score, always)

In this order, no exceptions:

1. **A reply from a prospect overrides everything.** It is answered within **5 minutes** of arrival (standing reply-SLA law; Court said "five minutes or ten minutes" — the law on record is 5, and the reply-SLA enforcer already runs every 5 minutes). The reply stops the lead's sequence, the timer restarts from the reply (§10), and **no score, however high, delays a reply.**
2. **A Court-gated item surfaced** (anything needing Court's decision: price movement, new commitments, legal/disclosure shape, first negotiation reply) is surfaced to Court the same pass it is spotted, and re-surfaced every pass until answered. It is never silently queued behind scored work.
3. **Most-overdue follow-up** (P1, by score).
4. **New Touch 1** (P3, by score).

## 6. Data discipline (lean by rule)

The scoring must not require taking in a huge volume of data.

1. **Score from data already collected first.** The bank/CRM record is the first and usually the only source.
2. **Cache it.** A lead is enriched once; the enriched fields are cached on the lead's own record and reused by every later scoring pass. Nothing is re-fetched per pass.
3. **Minimal enrichment field set** — these fields only, each from an official/public source:

| Field | Source | When gathered |
|---|---|---|
| `title_seniority` | The org's own site / the bank hook's source page | At Touch 1 prep |
| `funding_signal` (yes/no + date) | The org's own announcement / the hook's source | At Touch 1 prep |
| `product_live_signal` (yes/no) | The org's own site | At Touch 1 prep |
| `segment` | Already in the bank record | Already collected |
| `fit_score` | Already in the bank record | Already collected |

4. **Refresh cadence:** enrich at Touch 1 prep; refresh only on a reply (new facts in the thread) or at a 90-day interval aligned to the re-engagement burst. No continuous collection.
5. **Compliance:** business-contact data from official/public sources only (the standing verified-source rule). No personal data beyond what is already banked. No scraping at volume. Storage stays in the existing bank/CRM files — **no new data store**.
6. **Retention tied to the lifecycle:** a lead's cached enrichment lives and dies with its record — cold storage after breakup + 90-day break; declines/opt-outs are purged from all scoring queues.
7. **Ambition cap:** if a value signal cannot be cached cheaply from an official source, it stays **unknown** (§4.4). Unknown never triggers bulk collection.

## 7. Capacity balance and the flex rule

Court's core tension, in his words: "constantly have a cycle of outreach going but we can't clog up our necessary cold outreach… and our window of responses for the day… get the most of what we have available."

Daily allocation, inside the 95/day ceiling, in this order:

**(a) Replies and overrides — uncapped, immediate, off-plan.** They are not batch-planned and do not wait for a lane. Planning **reserves headroom** for them: the day's batches are planned to 95 minus a **reply reserve of 5**, i.e. planned sends ≤ 90. If replies exceed the reserve on a given day, the day's lowest-scored cold Touch 1s defer (never a warm due, never a reply).

**(b) Warm follow-up dues — served in full, first.** All P1 then P2 dues for the day are allocated warm-lane slots before any cold send is counted. Warm dues are never flexed down.

**(c) New cold Touch 1s — flex, with a floor.** The cold floor is **10 Touch 1s/day, never zero** — cold outreach is necessary and keeps cycling even on the heaviest follow-up day. Above the floor, cold flexes with the day's warm load:

```
cold_today = clamp( 95 − reply_reserve(5) − warm_dues_today , 10 , 25 )
```

- Light warm day (warm dues ≤ 65): cold runs at the full 25.
- Heavy warm day (warm dues = 80): cold = 95 − 5 − 80 = **10** (the floor). The Touch 1s that did not send roll to the next day **in score order** and keep their rank — flexing delays a batch, it never drops a lead.
- A day's total planned sends never exceed 90; the 5-send reserve is spent only by actual replies.

**Existing-backlog protection:** warm dues that predate a new vertical's entry (for example the 76-due backlog on record 2026-12-18: Touch 4 = 51, Touch 2 = 24, Touch 3 = 1) are served before that vertical's follow-ups of the same tier. **Decision D-1, flagged for Court, not assumed:** whether a new vertical's P1 item may ever outrank an older existing due purely on score. Until Court decides, it may not.

## 8. Corner-tab display spec (plan spec only — nothing is built by this document)

Every lead record carries a dedicated field set, shown **first, like a corner tab on the lead's file**, readable without opening the record:

- `priority_score` — the 0–100 number.
- `priority_tier` — P0 / P1 / P2 / P3 / P4.
- `urgency_reason` — one line, plain words: e.g. `Touch 4, 3 days overdue` · `replied 12 min ago` · `Touch 1 ready` · `Touch 7 due tomorrow`.
- `score_confidence` — FULL / PARTIAL / THIN (§4.4).
- `score_verified_at` — timestamp of the last accuracy verification (§9). A tab older than 24 hours without re-verification displays as **stale** (see §9).

Example tab rendering:

```
┌ 51 · P1 · Touch 4, 3 days overdue · PARTIAL · ✓ 07:55 ┐
   Gagan Kochar — Crunchfish
```

The tab **recomputes on every touch sent, every reply received, and every day rollover** — and is re-verified per §9.

## 9. Score accuracy loop (a score that is not checked decays)

The priority score must be checked back against reality on a set cadence:

1. **Daily verification pass, before the send run.** Compare every active lead's score inputs against the CRM record, the send logs, and the reply logs. Correct, before anything sends:
   - stale urgency reasons (a touch marked overdue that was in fact sent),
   - touches already sent still queued as due,
   - replies already answered still showing as waiting,
   - next actions missing (feeds the §3 orphan check, same pass).
2. **Event verification, on every reply.** A reply recomputes that lead's score and tab immediately — it becomes P0, its sequence stops, its SLA clock starts.
3. **Staleness:** `score_verified_at` is stamped at each verification. A score not re-verified within 24 hours is treated as **decayed**: its tab shows stale, and the daily pass must re-verify it before that lead can be selected for a send. No send is ever made on a stale score.

## 10. What happens on a reply (any touch)

1. The lead's scheduled sequence **stops immediately** — no further touches are sent on the old chain.
2. The reply is **answered within 5 minutes** (§5), from the full message body, shortest complete reply that removes the blocker. The answer is logged to both send logs (§2, rule 5).
3. **Timer restart rule:** the lifecycle clock restarts from the reply exchange, not from the last scheduled touch. The next action on the record is set by the reply's content: an owed item (docs, spec, link) is sent the same pass it is spotted; a question is answered and the follow-up is scheduled from the answer's send date under §2 spacing, owned by the warm lane.
4. No-orphan rule applies to replies too: the answer send writes its own `next_touch_*` fields at the moment it goes out (§3). A replied lead is never left without a next action either.
5. A decline or opt-out in a reply is terminal: §2 rule 4, purged from all queues, never recycled.

## 11. Recursion clause

Every rule in this file states its own check: the lifecycle is checked by the daily reconciliation (§3), the score by the accuracy loop (§9), capacity by the flex calculation run fresh each day (§7), and persistence by the hash verification in the send plan. A rule whose check fails is reported the same day, with the count and the affected leads — never silently.

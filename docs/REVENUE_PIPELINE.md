# Revenue pipeline runbook

Covers the lead store, the referral/rewards ledger, and the operator CLI.
Code: `src/sincor2/revenue_pipeline.py`, `lead_notify.py`,
`blueprints/revenue.py`, `revenue_admin.py`.

## What gets stored

| Surface | Route | Stored |
| --- | --- | --- |
| "Talk to sales" / Ask now / any contact form | `POST /contact` | inquiry (email, name, message, referral code) |
| Free VENOM scan, optional step | `POST /scan/report` | email + rating + finding counts only — never files, never findings |
| Rewards join | `POST /rewards/join` | owner email, referral code |
| Referral link | `GET /r/<code>` | click, cookie `sincor_ref` (90 days, HttpOnly, SameSite=Lax) |

Every referral event is appended to `referral_events` with
`hash = sha256(prev_hash | code | event | meta)`. `verify_chain()`
returns False the moment any past row is edited.

## Configuration

| Env | Default | Meaning |
| --- | --- | --- |
| `SINCOR_REVENUE_PIPELINE` | `1` | `0` disables all capture writes (kill switch) |
| `RESEND_API_KEY` | unset | unset = mail is recorded as `skipped`, nothing sent |
| `SINCOR_EMAIL` | `support@getsincor.com` | From address |
| `SINCOR_LEAD_NOTIFY_EMAIL` | `court@getsincor.com` | Sales alert inbox |
| `SINCOR_LEAD_EMAIL_DAILY_CAP` | `80` | Max sends/day from this module |
| `SINCOR_POSTAL_ADDRESS` | unset | CAN-SPAM footer; set it |
| `SINCOR_PUBLIC_BASE_URL` | `https://getsincor.com` | Base for links/unsubscribe |
| `SINCOR_REWARD_DIRECT_PCT` | `10` | % of referred first engagement |
| `SINCOR_REWARD_DIRECT_CAP_USD` | `2500` | Cap |
| `SINCOR_REWARD_SECOND_PCT` | `3` | % one level up |
| `SINCOR_REWARD_SECOND_CAP_USD` | `750` | Cap |
| `SINCOR_REWARD_MIN_ENGAGEMENT_USD` | `3500` | Floor (matches store listing floor) |

Rewards are **store credit**, never cash or tokens, and carry no income
guarantee. They are recorded as `reward_pending` and only become
`reward_approved` / `reward_paid` through the CLI.

## Operator CLI

```bash
python -m sincor2.revenue_admin stats            # leads, referrals, pending/approved cents, chain intact
python -m sincor2.revenue_admin leads --kind sales_inquiry
python -m sincor2.revenue_admin link someone@company.com
python -m sincor2.revenue_admin referral ABC234
python -m sincor2.revenue_admin verify
# A referred company pays a first engagement ($3,500):
python -m sincor2.revenue_admin credit ABC234 3500 --ref INV-1029 --confirm   # records pending credit
python -m sincor2.revenue_admin approve ABC234 350 --confirm                  # founder approves
python -m sincor2.revenue_admin pay ABC234 350 --note "applied to INV-1050" --confirm
python -m sincor2.revenue_admin block ABC234 --reason "self referral" --confirm
```

`credit` only works on the **first** engagement per code; repeat
payments are ignored by design. The second-degree credit (3%) is added
automatically to the referrer's own referrer, one level up, never deeper.

Run the CLI on the Railway shell so `SINCOR_DATA_DIR` points at the
production data directory.

## Reading the admin API

`GET /api/revenue/leads` with header `X-Admin-Key: <ADMIN_API_KEY or
ADMIN_PASSWORD>` returns masked leads, stats, leaderboard, and
`chain_intact`.

## Safety notes

- Mail is attempted **after** the lead row is committed; a Resend outage
  never loses a lead.
- Email is checked against the suppression list, and every message
  carries a signed one-click unsubscribe link when one can be signed.
- No secrets, file contents, wallet keys, or payment data are stored.
- Store credit is never applied to a customer's invoice automatically.

## Pilot to Flagship playbook (founder priority, 2026-12-15)

Goal: the same customer buys the $3,500 VENOM Pilot, receives it, is very satisfied, and moves to the $9,500 Flagship within 30 days of delivery. The Pilot fee is credited in writing on the Flagship scope.

| When | What SINCOR does | Where |
|---|---|---|
| Before the Pilot | Scope call, written scope, success criteria. No work before both sides sign off. | /venom/pilot |
| Day 0 | Kickoff, access to code or a local fork (never keys). | /venom/pilot |
| Days 1 to 13 | Findings with working proofs, the manual, the fix, independent re-test. | Delivery |
| Day 14 | Certified manual, debrief call, prioritized plan. Ask one question: "What would make this worth recommending to a peer?" Record the answer in the lead. | Debrief |
| Day 14 or 15 | Send the credit offer to the customer: `python -m sincor2.revenue_admin pilot-offer --email <pilot buyer> --ref <invoice or payment ref> --delivered YYYY-MM-DD --confirm`. The email carries a personal claim link with the 30-day deadline. | CLI on Railway shell |
| Day 21 | One check-in only if no claim: "Any questions on the Flagship scope?" (manual, from Court). No pressure tactics. | Email |
| Day 30 | Credit window closes. If the customer says not yet, record why. | Leads |

The claim form is at /venom/flagship. It stores the request as a lead with source `flagship_credit_claim` and a `[Flagship credit claim — pilot ref: ...]` prefix, alerts the owner, and acknowledges the customer. Nothing is charged. The credit is applied by a human on the written Flagship scope, then recorded in the ledger with `credit` / `approve` / `pay`.

Honesty rules: never promise a result, never sell a maybe, never claim audits that were not done. A satisfied Pilot customer is the best salesperson; the Flagship offer is a continuation of the same work, not a new sale.

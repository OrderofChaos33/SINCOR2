# The Partner Network

The Partner Network is SINCOR's referral program. The pitch fits in one
line: **your audience, our close, your share.**

A partner introduces buyers to SINCOR. When a referred buyer pays, the
partner receives a flat **10 percent** of the sale. One level only: there
are no tiers, no overrides, and no second level of any kind.

## The rules that never change

- **Partners never hold money.** Buyers always pay SINCOR directly, as
  merchant of record. A partner never touches buyer funds and is never
  asked to forward money to anyone.
- **Joining is free.** No purchase, deposit, or inventory is required at
  any point.
- **The split follows the referral code.** The buyer's entry of the
  partner's referral code is what attaches the sale to the partner.
- **No earnings claims.** SINCOR publishes the mechanics (the 10 percent)
  and real payout data. It does not publish worked examples of what a
  partner "could" earn, because until payouts exist, examples are fiction.

## How to join

1. Apply on the partners page: https://getsincor.com/partners
2. Accept the partner terms. The terms you accept are hashed and recorded
   against your application.
3. Clear the approval checks (below).
4. Receive your referral code and start introducing buyers.

## Approval checks

Approval is a multi-step verification, and it fails closed: a check that
cannot complete leaves the application in `checks_pending`. It never
passes by default.

1. **Identity details** on the application.
2. **OFAC sanctions screening** of the partner's legal name against the
   U.S. Treasury SDN list, and of the payout wallet when one is on file.
   A confirmed match blocks approval.
3. **Payout route** on file: a PayPal address for fiat payouts, or a
   wallet for USDC payouts on the x402 rail.

Approval and payability are separate states. A partner can be approved
before a tax form is on file; commissions accrue, but no payout dispatches
until the tax form is recorded. The ledger flags a partner's calendar-year
paid total at the 2026 Form 1099 threshold of $2,000.

## How the split works

The split is computed when a referred sale settles, and it is recorded in
an append-only, hash-chained ledger. Every event in that ledger (accrual,
dispatch, queueing with its reason, reversal) stays on the partner's
statement. Nothing is edited or deleted after the fact.

- **On the x402 rail (USDC on Base):** the partner share is dispatched at
  settlement itself. It is as close to instant as the rail allows.
- **On PayPal:** dispatch is attempted immediately on order capture.
  PayPal payouts require PayPal's Payouts permission and SINCOR's PayPal
  REST credentials to be live. Until both are in place, payouts **queue**
  with the reason recorded in the ledger and shown on the partner's
  statement (for example `paypal_not_configured` or `tax_form_missing`).
  SINCOR does not promise same-day PayPal payout until PayPal confirms the
  permission.
- **Refunds and chargebacks:** a reversed sale posts a reversal event.
  The partner's balance can go negative in the ledger, and future
  commissions are netted against it before any new payout dispatches. On
  the x402 rail, where a settled USDC payment cannot be pulled back
  on-chain, this ledger netting is how clawback works.
- **Cadence:** the default is dispatch as soon as the rail allows. A
  monthly cadence exists as a per-partner setting for partners who ask
  for it.

The full mechanics, step by step, are in
[How the partner split works](how-to/partner-split.md). A worked walkthrough
is in [Tutorial 3](tutorials/partner-referral-first-split.md).

## What partners get

- A referral code and a statement that shows every event on their account.
- First-25 Verified Partners are featured on the SINCOR homepage.
- One program, one scheme. The old /rewards scheme has been retired and
  replaced with a notice pointing here; its historical ledger is preserved
  read-only.

## Questions

Start with the [FAQ](faq.md). Anything else goes through the contact page:
https://getsincor.com/contact

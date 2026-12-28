# How the partner split works

The Partner Network pays a flat 10 percent of a referred sale to the
partner who referred it. This page is the mechanics: when the split is
computed, how it moves on each rail, what can delay it, and how reversals
work. The program overview is in [The Partner Network](../partners.md).

## The one-paragraph version

A buyer enters a partner's referral code and pays SINCOR. At settlement,
the ledger records a 10 percent share for the partner. On the x402 rail
the share dispatches at settlement. On PayPal the share dispatches as soon
as PayPal's payout machinery allows, and queues with a stated reason until
it does. Partners never hold buyer money at any point.

## Step by step

### 1. Attribution

The split follows the referral code the buyer enters. No code, no split;
the code is the whole attribution mechanism, which keeps it auditable.

### 2. Capture

The buyer pays SINCOR as merchant of record. Fiat sales run through
PayPal, SINCOR's only fiat rail. Machine sales run in USDC on Base
through x402.

### 3. Accrual

At settlement, the partner ledger appends an accrual event: sale, code,
partner, and 10 percent share. The ledger is append-only and hash-chained,
with tamper checks, so an accrual cannot be quietly edited later.

### 4. Dispatch

**x402 rail.** The share is dispatched in USDC at settlement itself.

**PayPal rail.** Dispatch is attempted immediately on order capture. Two
gates can hold it:

- `SINCOR_PAYPAL_PAYOUTS_APPROVED`: live dispatch waits on PayPal's
  Payouts permission being confirmed for SINCOR's account.
- PayPal REST credentials on the production service: until they are set,
  the payout queues with reason `paypal_not_configured`.

A queued payout is not a lost payout. It sits in the ledger with its
reason, visible on the partner's statement, and dispatches when the gate
opens. SINCOR does not promise same-day PayPal payout until PayPal
confirms the permission; anyone who promises you otherwise is guessing.

### 5. The tax-form gate

A partner can be approved and accrue commissions with no tax form on
file, but no payout dispatches until the tax form is recorded. The queue
reason is `tax_form_missing`. The ledger tracks each partner's
calendar-year paid total and flags it at the 2026 Form 1099 threshold of
$2,000. Payouts sent through PayPal are reported by PayPal (Form 1099-K);
payouts sent on-chain in USDC are SINCOR's Form 1099-NEC responsibility.

### 6. Screening at payout

The payout wallet is re-screened against the OFAC sanctions list before
every dispatch, the same fail-closed screen used at approval. A screen
that cannot complete holds the dispatch in a pending state; it never
passes by default.

### 7. Reversals and netting

If a sale is refunded or charged back, the ledger posts a reversal event.
On the x402 rail a settled USDC payment cannot be pulled back on-chain,
so clawback works by netting: the partner's ledger balance goes negative
and future commissions are applied against it before any new payout
dispatches. The partner terms, accepted at application and hashed against
the application, state this plainly.

### 8. Cadence

Default cadence is dispatch as soon as the rail allows. A monthly cadence
exists as a per-partner setting: splits accrue and stay queued until the
monthly run dispatches them.

## What a partner sees

A statement built from the same ledger: every accrual, dispatch, queue
(with its reason), and reversal, in order, with the hash chain behind it.
If a number on the statement ever disagrees with the ledger, the ledger
wins, and that disagreement is itself a reportable bug.

## Worked walkthrough

[Tutorial 3](../tutorials/partner-referral-first-split.md) follows one
referral from signup to first split.

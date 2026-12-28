# Tutorial 3: a partner referral, from signup to first split

**What you will do:** follow one referral through the Partner Network:
apply, pass approval, get a referral code, watch a buyer use it, and see
the 10 percent split accrue and dispatch. The mechanics are defined in
[How the partner split works](../how-to/partner-split.md); this is the
story of one pass through them.

**Time:** the application takes minutes. Approval is a SINCOR-side
review; the walkthrough starts at "approved."

## Step 1: Apply

Go to https://getsincor.com/partners and submit the application. You will
provide:

- Who you are and where your audience lives
- How you plan to refer (content, community, direct introductions)
- A payout wallet, and a PayPal payout email if you want fiat payouts
- Your tax-form status
- Acceptance of the partner terms. The terms version is hashed against
  your application, so the exact text you accepted is provable later.

## Step 2: Pass the approval checks

Approval runs in order, and any step can hold the application in a
pending state:

1. **Sanctions screen (fail-closed).** Your name and payout wallet are
   screened against the OFAC sanctions list. A screen that cannot
   complete is a hold, never a pass.
2. **Wallet format.** A malformed wallet stops here.
3. **Referral-intent note.** A person reads what you wrote. Vague or
   deceptive referral plans do not pass.
4. **Terms acceptance.** The recorded hash must match a published terms
   version.

Approved applications receive a referral code. Applications that cannot
earn sit in a pending state with the reason recorded; nothing about the
process is a black box.

## Step 3: Share the code

Your code travels with your content: a link, a post, a direct
introduction. The buyer enters the code at purchase. Attribution follows
the code and only the code, which is what makes the split auditable: no
code at checkout, no split, and no argument afterward about who sent
whom.

## Step 4: The buyer pays

Say the buyer buys the Pilot, $3,500, through PayPal (SINCOR's only fiat
rail), and enters your code. SINCOR is merchant of record; the money goes
buyer to SINCOR. At no point does it pass through your hands. Partners
never hold money.

## Step 5: The split accrues

At settlement, the partner ledger appends an accrual:

- Sale: the Pilot order
- Referral code: yours
- Share: 10 percent of $3,500 = **$350**
- Rail: PayPal

The accrual is a hash-chained ledger event. It cannot be edited after the
fact; corrections are new events.

## Step 6: Dispatch, honestly

On the PayPal rail, dispatch is attempted immediately on order capture.
Two gates decide whether the $350 moves now or queues:

- **PayPal Payouts permission.** Until PayPal confirms SINCOR's Payouts
  permission, live dispatch waits. Your $350 queues with that reason on
  your statement.
- **Tax form.** If your tax form is not on file, dispatch queues with
  reason `tax_form_missing`, even though the accrual itself is final.

Before dispatch, your payout destination is re-screened against the
sanctions list. When both gates are open, the payout sends, and your
statement shows the dispatch next to the accrual.

Had the same sale settled in USDC through x402 instead, the split would
have dispatched at settlement itself, with no queue.

## Step 7: If the sale refunds

The ledger appends a reversal. On the PayPal rail the payout is recovered
through PayPal's mechanics. On the x402 rail, settled USDC cannot be
pulled back on-chain, so your ledger balance goes negative by the share
amount and your next commissions net against it before anything new
dispatches. This is in the terms you accepted in step 1.

## What you have at the end

- A referral code that attributes sales to you.
- A statement that shows every accrual, queue (with reason), dispatch,
  and reversal, backed by a hash-chained ledger.
- A split that never required you to touch buyer money, hold funds, or
  recruit anyone.

**Questions the tutorial raised:** [FAQ](../faq.md) and
[Troubleshooting](../troubleshooting.md).

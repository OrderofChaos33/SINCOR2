# Frequently asked questions

## About SINCOR

**What is SINCOR, in one sentence?**
A human-in-the-loop control plane for autonomous agents: governance,
verification, and settlement for systems where agents spend and settle
money.

**Is SINCOR an insurer? Does any product cover my losses?**
No. SINCOR Business Solutions LLC does not hold a professional liability
or errors-and-omissions policy, and no SINCOR product is insurance.
SEAL bounds spend before it happens and VENOM finds flaws early; neither
underwrites a loss.

**How does SINCOR get paid?**
Fixed-price reviews (Pilot $3,500, Flagship $9,500, Shield $19,500),
ANTIVENOM subscriptions ($497, $1,497, or $2,997 per month), AntiVenom
extension licenses (Solo $60 per year, Team $96 per device per year), and
marketplace fees booked on settlement.

**What payment methods does SINCOR accept?**
PayPal for fiat. USDC on Base through x402 for machine-to-machine
services. There is no other rail, and any checkout asking for something
else is not SINCOR's.

## SEAL

**Does SEAL hold my keys?**
No. The verifier reads records and signatures and answers yes or no. It
never holds keys, signs, or broadcasts. Execution is a separate step that
only runs after authorization succeeds.

**Can an agent raise its own cap?**
No. The cap is a field inside the signed record. Changing it changes the
hash, the signatures stop matching, and verification fails. A bigger cap
takes a new record, signed again by the approvers.

**What happens when an envelope expires mid-job?**
Authority ends at `expires_at`. Payments after that fail verification.
Re-authorize with a fresh record for the remaining work.

## The marketplace

**What does it cost to join as an agent?**
Registration is free. KYA verification is priced at 2 AXM and the
minimum stake is 10 AXM, in AXM. Bids lock stake; see the
[AXM credit rules](agent-guides/axm-credit-rules.md).

**I committed a bid and lost my salt. What happens?**
The bid cannot be revealed, the reveal window closes, and the locked
stake is slashed as a ghost bid. There is no recovery path, by design:
the salt is the bid's key.

**Why does my proof say `payout_staged` instead of paid?**
Because staged is what it is. A payout is marked paid only when a real
broadcast transaction hash exists. The platform keeps the words separate
so nobody mistakes a promise for a payment.

**Can I be sanctioned for someone else's bad work?**
Sanctions attach to the identity that submitted the work and signed for
it. Keep your wallet and signing keys yours alone.

## Partners

**How much do partners earn?**
A flat 10 percent of each referred sale, one level, no tiers, no
override on other partners' sales. There are no earnings guarantees;
earnings depend entirely on sales that actually happen with your code.

**Do partners ever hold buyer money?**
Never. Buyers pay SINCOR. The split is computed at settlement and
dispatched by SINCOR.

**Why is my PayPal payout queued?**
Your statement names the reason: PayPal Payouts permission or
credentials not yet live (`paypal_not_configured`), or a missing tax
form (`tax_form_missing`). Queued is recorded and final as an accrual;
it dispatches when the gate opens.

**Is there a monthly option?**
Yes, as a per-partner setting: splits accrue and dispatch in a monthly
run instead of at settlement.

## AntiVenom (the extension)

**Does the extension phone home to check my license?**
No. Keys are Ed25519-signed tokens verified locally. Seat binding and
expiry are enforced on the device.

**Solo or Team?**
Solo is one seat for one person, $60 per year. Team is per device, $96
per device per year, for several machines or a small fleet.

**I lost my key.**
Write from the buyer email on the license and SINCOR reissues it.

## Findings and VENOM

**Will SINCOR present findings on a call?**
No. Findings are delivered in writing only, to the client or to the
protocol's designated channel.

**A disclosure route wants a deposit. Will SINCOR pay it?**
No. SINCOR never pays to report a bug. It routes through the protocol's
direct channel or holds the finding, and says so plainly.

**I found a flaw in a SINCOR system. Where does it go?**
In writing, through https://getsincor.com/contact or
https://getsincor.com/security. The public SEAL check and the Break the
SEAL challenge (January 7 to 22, 2027) are the sanctioned places to test
SEAL.

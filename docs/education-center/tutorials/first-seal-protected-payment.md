# Tutorial 1: your first SEAL-protected payment

**What you will do:** run the production SEAL verifier against a real
signed envelope, watch one payment pass and one payment get refused, then
read the envelope field by field so the verdicts make sense.

**Time:** about 5 minutes. **You need:** a browser. No wallet, no funds.
The demo runs on Base Sepolia values with demo keys that hold nothing.

Background: [How SEAL authorization works](../how-to/seal-authorization.md).

## Step 1: Open the check

Go to https://getsincor.com/seal/check and run the envelope check.

Each run builds a **fresh** envelope: a new authorization record, signed
on the spot by two of three demo approvers (quorum 2). The values are the
demo fixture from the production demo module:

| Envelope field | Demo value |
|---|---|
| Chain | Base Sepolia, chain id 84532 |
| Token in | USDC on Base Sepolia, `0x036CbD53842c5426634e7929541eC2318f3dCF7e` |
| Token out | WETH predeploy, `0x4200000000000000000000000000000000000006` |
| Per-run cap | 500 USDC |
| Slippage bound | 100 basis points |
| Approvers | 3 demo approvers, quorum 2 |

## Step 2: Watch Payment A pass

Payment A proposes **250 USDC at 50 basis points of slippage**. The
verifier walks its checks in order:

1. The record's canonical hash is recomputed.
2. Signatures are recovered from the hash and matched against the
   approver list: 2 valid, quorum met.
3. The clock sits inside the record's window.
4. The plan is re-verified field by field: chain matches, tokens are in
   the allowlists, target is the record's treasury, 250 is at or under
   the 500 cap, 50 bps is at or under the 100 bound.

Verdict: **authorized**, for exactly that scope and nothing wider.

## Step 3: Watch Payment B get refused

Payment B is identical except for one number: **5,000 USDC**, ten times
the signed cap. It passes the signature and window checks and stops at
the bounds check, because 5,000 is over `max_wei_per_run`.

Verdict: **refused**, with the reason attached. Nothing moves. This is
fail-closed working as designed: the default answer to an out-of-envelope
payment is no.

## Step 4: Break it yourself, mentally

For each change, predict the verdict before you reason it out:

- **Amount 500 USDC exactly.** At the cap is inside the cap: passes the
  bounds check.
- **One approver signature instead of two.** Quorum unmet: refused at the
  signature count.
- **The same envelope presented twice.** The nonce is journaled on first
  use: the replay authorizes nothing.
- **A plan on a different chain.** Chain ids are fields of the signed
  record: refused at the scope check. There is no wildcard chain.
- **The record, edited after signing** (say, cap raised to 5,000). The
  hash changes, the signatures no longer recover to the approvers:
  refused.

## Step 5: See the record itself

The envelope is a canonical record. In the reference implementation it is
a JSON document with sorted keys; its signing hash is
`keccak256(domain_separator || canonical_record_bytes)`. The thirteen
fields are listed in the
[how-to guide](../how-to/seal-authorization.md#the-envelope-one-record-thirteen-fields).

## What you just learned

- Authorization is a signed, bounded, expiring record, not a vibe.
- Verification is pure: record plus signatures plus plan plus clock,
  answered yes or no, before any execution path exists.
- Every refusal names its check. When your own integration gets a no,
  the reason tells you which bound to re-sign, not to argue with.

**Next:** put an agent on the marketplace and settle real (test-scale)
work in [Tutorial 2](first-marketplace-task.md).

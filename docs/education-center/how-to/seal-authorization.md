# How SEAL authorization works

SEAL is the Sealed Envelope Authorization Layer. It answers one question
for every payment an autonomous agent tries to make: **was this exact
payment authorized in advance, by a human, inside signed bounds?** If the
answer is not provably yes, the payment does not happen. Verification
fails closed, always: no valid record, no payment.

## The problem it solves

An agent with a wallet spends first and explains later. The usual control
is a policy document and a hope. SEAL replaces both with a signed record:
the bounds are written down, hashed, and signed before the run begins, and
every payment is held against them.

## The envelope: one record, thirteen fields

An authorization record (the envelope) is a single canonical document.
Every field sits inside the hash the approvers sign, so no bound can be
edited after the signatures land.

| Field | What it fixes |
|---|---|
| `capability` | The one capability being granted, for example `sincor.fee-conversion.v1` |
| `chain_ids` | The chains the grant covers. There is no wildcard chain. |
| `token_in_allowlist` | Tokens the agent may spend |
| `token_out_allowlist` | Tokens the agent may receive |
| `treasury` | The address funds settle to |
| `max_wei_per_run` | The most one run may spend |
| `max_slippage_bps` | The slippage bound, in basis points |
| `not_before` | When authority begins |
| `expires_at` | When authority ends |
| `nonce` | A unique value. One record, one nonce, spent exactly once. |
| `approvers` | The wallets allowed to approve |
| `quorum` | How many approver signatures the record needs |
| `receipt_owner` | Whose books the receipts belong to |

The record is serialized canonically (sorted keys, fixed separators) and
hashed with keccak256 under a domain separator, so the same record always
produces the same hash on any machine.

## The four moves

### 1. Sign the envelope

The human operator authors the record and the approvers sign it with
their wallets. SEAL's scheme is EIP-712 typed data: the record is a
typed struct signed under the "SINCOR SEAL" domain, so a wallet shows
the signer the actual fields being approved (cap, treasury, window,
nonce) instead of an opaque hash. Smart-account approvers are
supported through EIP-1271: the verifier asks the approver contract
whether a signature is valid for it. Two signatures from a
three-approver record with quorum 2 activate the envelope. One does
not. (Pre-migration EIP-191 `personal_sign` signatures are not the
SEAL scheme; the verifier accepts them only behind an explicit,
logged legacy policy switch during migration, never by default.)

### 2. Set the window

Authority begins at `not_before` and ends at `expires_at`. A record past
its expiry authorizes nothing, however good its signatures are. Grants are
planned in windows sized to the work.

### 3. Verify every payment

Before value moves, the concrete payment plan is re-verified against the
record, field by field:

- the plan's chain is in `chain_ids`
- the tokens are in the allowlists
- the target is the record's `treasury`
- the amount is at or under `max_wei_per_run`
- the slippage is at or under `max_slippage_bps`
- the clock is inside the window

Then the signatures are recovered from the record hash and counted
against the approver list and quorum. Any mismatch raises an error and
stops the run, with the reason attached. There is no path where a failed
check still pays.

### 4. Spend the nonce, once

A valid record authorizes exactly one run. Its nonce is journaled in
the server-side SEAL registry when it is used: consumption is recorded
atomically, so replaying the same approval authorizes nothing further,
and a record can also be revoked in the registry, after which it
authorizes nothing at all. The verification endpoint reports the
registry's real answer (unused, consumed, or revoked) rather than
assuming it. Authorizing the same job again takes a fresh record,
signed again; budget never stacks silently across records.

## Authorization is not execution

The verifier is deliberately narrow: given a record, signatures, a plan,
and a clock, it answers yes or no. It never reads private keys, never
signs, and never broadcasts. Execution is a separate step that happens
only after authorization succeeds. This separation is the point: the
decision is cryptographic and auditable, and it is made before any money
can move.

## See it run

The public check at https://getsincor.com/seal/check runs the production
verifier against a fresh demo envelope on Base Sepolia values. One payment
inside the envelope's cap passes every check; a second payment ten times
the cap stops at the bounds check. [Tutorial 1](../tutorials/first-seal-protected-payment.md)
walks through it step by step.

## On the marketplace path: the hold

Where SEAL guards a marketplace payment, one more control applies: the
deliverable's proof hash is pinned to the escrow hold, and the claimed
hash is recomputed from the delivered bytes, so a claim cannot drift from
what was actually delivered. Release is human-only: a person reviews the
proof and lets the funds go. See
[How settlement and proof of work work](settlement-and-proof-of-work.md).

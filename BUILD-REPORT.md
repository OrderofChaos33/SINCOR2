# BUILD REPORT — Break the SEAL challenge contracts

Built 2026-11-28 on branch `xioix/seal-challenge-vault` (worktree
`~/workspace/sincor2-seal-vault`, base `ee0d3834`). Local commits only.
Nothing pushed, nothing broadcast, no keys touched.

## What was built

| File | What it is |
|---|---|
| `contracts/modules/SealChallengeVault.sol` | The challenge contract named in rules.md. Designates the hub, challenge signer, guardian (audit committee), founder, deadline; relays attempts to `SincorSettlementHub.verifyAndSettleSeal`; latches the first accepted forgery; runs the adjudication state machine. |
| `contracts/modules/SealPrizeVesting.sol` | The prize lock for the 25,000 AXM. 90-day cliff, then linear unlock over 360 days (12 × 30-day months), following `CreatorToken.vestedAmount()`'s linear pattern. |
| `tests/pytest/test_seal_challenge_vault.py` | eth-tester suite, 20 tests (see below). |
| `script/DeploySealChallenge.s.sol` | Foundry deploy script in the exact conventions of `DeploySettlementHub.s.sol` (keyless simulation, env-driven, broadcast-gated manifest). Two modes: `pair` (Sepolia: vesting + vault, automatic wiring) and `vesting-only` (prize chain: vesting operated by the committee). NOT executed — this environment has no forge binary and no `lib/forge-std`, the same constraint the pre-existing Hub script sits under. The two contracts themselves are compile-verified by the test suite (solc 0.8.24, viaIR, optimizer 200). |
| `docs/deployment/SEAL_CHALLENGE_DEPLOY_CEREMONY.md` | Numbered ceremony runbook in the `AUCTION_DEPLOY_CEREMONY.md` conventions: prepare → dry run → deploy Hub → deploy pair → deploy prize vesting → signer setup txs → allocate prize → test matrix → fill `[PENDING]` fields → publish. |

## Design decisions (where the Hub interface forced a choice)

1. **Two win paths, one latch.** The trustless path is `vault.attempt()`:
   the Hub call and the latch happen in one transaction, emitting
   `ChallengeBroken(winner, taskId, envelopeHash)` where `envelopeHash`
   is the envelope's true EIP-712 digest, computed from the Hub's own
   `DOMAIN_SEPARATOR` / `SEAL_TYPEHASH`. But an ERC-20 approval cannot
   restrict callers, so a breaker can also call the Hub directly — and
   rules.md counts a direct `SealSettled` as the same win. Contracts
   cannot read event logs, so that path is latched by
   `guardian`-only `adjudicateWin()`, emitting the same event. This is
   the one committee-gated latch; the committee's published receipt is
   its accountability layer, exactly as rules.md frames adjudication.
2. **Vesting wiring: one contract, two deployments.** The challenge is
   testnet; the prize token is the real (mainnet) AXM, and no contract
   can call across chains. `SealPrizeVesting` therefore takes a single
   `operator` (set once by the founder): on Sepolia the operator is the
   vault and `confirmWin()` starts the lock automatically (this wiring
   is what the tests exercise end-to-end); on the prize chain the
   operator is the audit committee, which calls `beginVesting` under
   its published receipt after the Sepolia confirmation. The vault
   accepts `vesting == address(0)` for this split.
3. **Revocation honesty.** The founder can recover the allocation only
   before a valid claim stands. In the automatic wiring this is
   enforced in code end-to-end (vault `reclaimPrize()` reverts while
   ClaimPending/Broken; vesting `reclaimTo()` reverts forever once
   begun). In the cross-chain wiring the pre-latch half rests on
   committee custody of the operator key plus the public
   `ChallengeBroken` event and published receipts — stated in the
   vesting contract's header, not hidden.
4. **Monthly math.** Rules promise "equal monthly installments" via the
   CreatorTokenFactory linear pattern. Implemented as that pattern:
   `vested = total * elapsed / 360 days`, gated by the 90-day cliff.
   Each 30-day month adds exactly total/12; at the cliff exactly
   total/4 is vested; fully unlocked at day 360. Constants use 30-day
   months so the boundary math is exact (verified to the wei in tests).
5. **Cancel cannot dodge a claim.** `cancel()` reverts while a claim is
   pending — a latched claim must be publicly adjudicated (confirm or
   void) first. Pause remains available at any time and blocks attempts
   and adjudications, but never blocks confirm/void of a latched claim.

## Adversarial self-review

- **Reentrancy on claim:** `attempt()` calls the Hub, which calls
  `transferFrom` on an external token before the latch is written. A
  hand-rolled `nonReentrant` mutex guards `attempt`, `release`, and
  `reclaimTo`. Proven by test: a hostile token whose `transferFrom`
  re-enters `attempt()` mid-settlement with a second valid envelope
  fails to latch; exactly one `ChallengeBroken` fires, for the outer
  envelope.
- **Anyone-can-latch:** the automatic latch requires the Hub itself to
  accept the envelope (wrong-key signatures revert in the Hub — tested)
  and the buyer to be the challenge signer (other buyers revert in the
  vault — tested). The only other latch is guardian-only.
- **Admin backdoors vs the published rules:** founder powers are pause,
  unpause, cancel (blocked during a pending claim), and prize reclaim
  (blocked from the moment a claim latches). The founder has NO
  function on the vesting contract once the operator is set, no way to
  change the beneficiary, no way to accelerate or revoke a begun
  schedule, and no upgrade path anywhere. Guardian powers are confirm
  (only after the full 14-day window), void (with a receipt hash bound
  into the event), adjudicate, pause, cancel (same pending-claim
  block). Every power emits a public event.
- **Queue-jumping:** a second accepted envelope while a claim is
  pending still settles on the Hub but cannot latch or displace the
  first winner (tested, including the second provider being paid).
- **Known limits, stated plainly:** `confirmWin()` reverts if the
  wired vesting contract is unfunded (`EmptyPrize`) — fund the prize
  before launch (ceremony step 7) so a confirmation can never stall on
  it. `setOperator` is one-shot: a wrong operator address is permanent
  for that deployment (redeploy is the fix; the ceremony verifies the
  operator from the deploy output). Tokens sent to the vesting contract
  after `beginVesting` are outside the prize snapshot and not
  releasable — allocate exactly once, exactly 25,000 AXM.

## Tests

`tests/pytest/test_seal_challenge_vault.py` — **20 passed** (solc
0.8.24, eth-tester/PyEVM, run solo with `--confcutdir=tests/pytest`):

latch fires once + second claim cannot jump the queue · wrong-key
forgery rejected, no latch, nonce untouched · other-buyer envelope
rejected by the vault · zero-sigil and expired envelopes bubble the
Hub's reverts · `envelopeHash` equals the EIP-712 digest · confirm
blocked at day 13 of the verification window, succeeds at day 14 and
starts vesting (clock starts at confirmation) · only the guardian
adjudicates · void claim reopens the challenge and a different breaker
can latch · adjudicated win path for direct-Hub breaks · cliff unlocks
nothing at day 89 (release reverts) · unlock math exact to the wei at
days 90 / 180 / 200 / 360 with cumulative releases equal to the prize ·
release pays only the beneficiary even when a stranger triggers it ·
pause blocks attempts and emits the public event, unpause restores ·
cancel ends the challenge and frees the prize · cancel blocked while a
claim is pending · deadline closes attempts, anyone can end, prize
reclaimable · reclaim works before a latch, locked during pending and
after Broken · strangers cannot reclaim/pause/cancel · hostile-token
reentrancy cannot double-latch.

Note on method: a true forgery cannot be produced in a test (that is
the challenge's bet), so latch tests sign with the challenge signer's
key as a stand-in for "an envelope the Hub accepted naming the signer."
Acceptance is the win condition; the vault neither knows nor cares how
an accepted envelope came to be accepted. This is documented in the
test file header.

## Exact remaining founder steps

1. **Merge gate:** review this branch; on your word it pushes and PRs
   like the rest of the train. (Not pushed.)
2. **Run the ceremony** (`docs/deployment/SEAL_CHALLENGE_DEPLOY_CEREMONY.md`)
   with your keys: deploy Hub (Sepolia) → deploy the pair (Sepolia) →
   deploy prize vesting (Base mainnet, `SEAL_DEPLOY_MODE=vesting-only`).
   The broadcasts are yours — deployer key in your shell only.
3. **Signer setup:** fund the challenge signer with test USDC and have
   it `approve` the Hub (setup only — that key never signs an envelope),
   then take the key offline.
4. **Allocate the prize:** one founder transfer of exactly
   **25,000 AXM** to the mainnet vesting address; verify
   `balanceOf(vesting) == 25000e18`, `begun() == false`.
5. **Fill the `[PENDING]` fields** in the launch package from the two
   manifests (vault address, signer address, vesting address, end
   date), confirm the allocation once more, and only then publish.

# Break the SEAL — Deployment Ceremony

Runbook for deploying `SincorSettlementHub` + `SealChallengeVault` +
`SealPrizeVesting` and taking the challenge live.
Scripts: `script/DeploySettlementHub.s.sol` (existing),
`script/DeploySealChallenge.s.sol` (pair + vesting-only modes).
Rules: `~/workspace/goals/agent-infra-partnership-outreach/files/BREAK-THE-SEAL-LAUNCH-2026-11-28/rules.md`.

## Standing rules

- Rehearse on Base Sepolia first. Every time. No exceptions for mainnet.
- Deployer key lives in the operator's shell env only
  (`DEPLOYER_PRIVATE_KEY`). Never in chat, never in a file, never in the repo.
- Use a freshly generated, gas-only deployer wallet. Retire it after.
- The challenge signer's key is used ONLY for the setup transactions in
  step 6 (receive test USDC, approve the Hub). It must NEVER sign a SEAL
  envelope — that is the entire premise of the challenge. Generate it
  fresh, keep it offline after setup. After step 6 the signer key signs
  NOTHING of any kind — no envelopes, no test envelopes, no drills, no
  messages. A test envelope signed by the signer key is not a test:
  correctly formed, with the current nonce, **it IS a winning claim**.
- The challenge signer key must never be used as
  `DEPLOYER_PRIVATE_KEY`, and `script/SettleDrillSepolia.s.sol` must
  never be run against the challenge Hub with any key whose address is
  the challenge signer. The drill signs a genuine SEAL envelope with
  whatever key it is given and submits it to whatever Hub it is given —
  run that way, it produces a real `SealSettled` from a legitimate
  signature: the premise dead and a win latched, with no cryptography
  broken.
- Guardian = the audit committee's **2-of-3 multisig (Safe)** address —
  never a single EOA. Create the Safe before deploying anything (step
  1). The guardian is fixed at vault construction and the vesting
  operator is one-shot: **neither can ever be changed after
  deployment.** Never represent adjudication as more than it is: a
  named committee deciding through a multisig, in public, with
  published receipts.
- Compliance checkpoint prints at every pre-flight; read it every time.
- Hardware-wallet device provenance: buy any hardware wallet direct from
  the manufacturer only — never a reseller, marketplace, or secondhand.
  Generate the seed on the device itself; never import a pre-supplied seed.

## 1. Prepare

```bash
git checkout xioix/seal-challenge-vault   # or main, once merged
export DEPLOYER_PRIVATE_KEY=0x...         # fresh, gas-only wallet
export SEAL_GUARDIAN=0x...                # audit committee 2-of-3 multisig (Safe) — create it BEFORE deploying; it becomes the vault guardian AND the mainnet vesting operator, and neither role can ever be changed after deployment
export SEAL_FOUNDER=0x...                 # founder address — REQUIRED by the deploy script; it reverts if unset (no silent default to the deployer)
export SEAL_CHALLENGE_SIGNER=0x...        # fresh address; key stays offline
export SEAL_DEADLINE=<unix seconds>       # challenge end date (rules.md)
```

Decide and write down before deploying:

- Challenge duration / deadline (fills the `[PENDING: end date]` in rules.md).
- Challenge signer USDC float: the forged envelope's `amount` is chosen
  by the breaker and settles out of the signer's test-USDC balance, so
  the float caps the size of a winning settlement. 100 test USDC is
  plenty; it is testnet money and it is also the Hub's fee source (5%
  of any settled amount goes to the fee treasury).

## 2. Dry run (no network sends)

```bash
# Hub (Base Sepolia defaults: USDC 0x036CbD53842c5426634e7929541eC2318f3dCF7e,
# treasury 0x09E2891432827D8835d2E9b83B25e2a5ba9612Ac)
# Simulate against a fork of the target chain (no --broadcast): the
# console chainId is then the real one, and the challenge script's
# broadcast chain guards are exercised by the step-3/4/5 broadcasts.
forge script script/DeploySettlementHub.s.sol --rpc-url https://sepolia.base.org

export SEAL_HUB=<hub address from the Hub run>
export SEAL_AXM=<test AXM / mock token address on Base Sepolia for rehearsal>
forge script script/DeploySealChallenge.s.sol --rpc-url https://sepolia.base.org
```

Confirm the plan from the console output: chain 84532, the vault's hub /
signer / guardian / founder / deadline all match step 1, vesting operator
= the vault address. A simulation must print "manifest NOT written".

## 3. Deploy the Hub (Base Sepolia)

Fund the deployer with a small amount of Base Sepolia ETH (faucet), then:

```bash
HUB_WRITE_MANIFEST=true forge script script/DeploySettlementHub.s.sol \
  --rpc-url https://sepolia.base.org --broadcast --private-key $DEPLOYER_PRIVATE_KEY
```

Expected: manifest written to
`onchain/deployments/base-sepolia-settlement-hub.json`. Record the Hub
address; export it as `SEAL_HUB`.

## 4. Deploy the challenge pair (Base Sepolia)

```bash
SEAL_WRITE_MANIFEST=true forge script script/DeploySealChallenge.s.sol \
  --rpc-url https://sepolia.base.org --broadcast --private-key $DEPLOYER_PRIVATE_KEY
```

Expected: `SealPrizeVesting` and `SealChallengeVault` deployed,
`vesting.operator == vault`, manifest written to
`onchain/deployments/base-sepolia-seal-challenge.json`. Record both
addresses.

**Read back before proceeding** (Basescan or `cast call`) — every value
must match step 1 exactly; any mismatch is a hard stop, and a wrong
deploy is abandoned, never repaired in place:

- `vault.hub()` == `SEAL_HUB`; `vault.challengeSigner()` == step 1.
- `vault.guardian()` == the committee multisig; `vault.founder()` ==
  `SEAL_FOUNDER`.
- `vault.challengeDeadline()` == `SEAL_DEADLINE` — unix **seconds**,
  equal to the published end date. (A milliseconds value here makes the
  on-chain deadline effectively eternal while the page says otherwise.)
- `vesting.token()` == the rehearsal token from step 2;
  `vesting.operator()` == the vault; `vesting.founder()` ==
  `SEAL_FOUNDER`.

## 5. Deploy the prize vesting (Base mainnet — where the real AXM lives)

The challenge runs on testnet; the prize token is the real AXM
(rules.md). The prize lock therefore deploys on Base mainnet, operated
by the audit committee multisig, which starts vesting under its
published receipt when a win is confirmed on Sepolia (step 11).

> **FRESH SHELL — no exceptions.** Start this step in a new shell (or
> unset every `SEAL_*` variable and re-export from step 1). Steps 2–4
> leave `SEAL_AXM` pointing at the Sepolia *rehearsal* token and
> `SEAL_DEPLOY_MODE` unset. Carrying either into this step deploys a
> mainnet vesting that watches the wrong token (the step-7 balance
> check reads the *real* AXM contract and would pass while the vesting
> contract watches garbage), or a mainnet *pair* wired to the Sepolia
> Hub with the vault — not the committee — as operator. The deploy
> script now refuses to broadcast vesting-only off 8453, pair off
> 84532, or any mainnet run whose `SEAL_AXM` is not canon — but the
> echo check below is how you catch it before the broadcast, not after.

```bash
export SEAL_DEPLOY_MODE=vesting-only
export SEAL_AXM=0x4c3fb66f14fbaa2088c9ae91017ba770da53715a   # canon AXM on Base mainnet (TOKEN_CANON.json) — no other value
# Echo-verify BEFORE broadcasting — all four lines, read them:
echo "mode=$SEAL_DEPLOY_MODE axm=$SEAL_AXM guardian=$SEAL_GUARDIAN founder=$SEAL_FOUNDER"
#   mode must print "vesting-only"; axm must print the canon address
#   above; guardian must be the committee multisig; founder must be
#   the founder (the script reverts if SEAL_FOUNDER is unset).
SEAL_WRITE_MANIFEST=true forge script script/DeploySealChallenge.s.sol \
  --rpc-url https://mainnet.base.org --broadcast --private-key $DEPLOYER_PRIVATE_KEY
```

Expected: vesting deployed, `operator == SEAL_GUARDIAN` (the committee
multisig), manifest at
`onchain/deployments/base-8453-seal-prize-vesting.json`. Record the
address — it fills the `[PENDING: vesting contract address — Base
mainnet]` in rules.md.

**Read back before proceeding** — hard stop on any mismatch; a wrong
deploy is abandoned (deploy a fresh vesting and use *its* address
everywhere), because the operator can never be changed after this
step:

- `vesting.token()` == canon AXM `0x4c3fb66f14fbaa2088c9ae91017ba770da53715a`.
- `vesting.operator()` == `SEAL_GUARDIAN` (the committee multisig).
- `vesting.founder()` == `SEAL_FOUNDER`.
- `vesting.begun()` == false.

> Sepolia rehearsal note: for the testnet rehearsal of the full loop,
> the pair deployment in step 4 already wires a vesting contract on
> Sepolia (with the rehearsal token). Step 5 is the production prize
> lock; do both, in this order, and rehearse against the Sepolia pair.

## 6. Challenge setup transactions (signer key — setup ONLY)

From the challenge signer's wallet (its only transactions ever, besides
receiving):

1. Receive the test-USDC float decided in step 1 (faucet / Circle test
   USDC on Base Sepolia, `0x036CbD53842c5426634e7929541eC2318f3dCF7e`).
2. `USDC.approve(<Hub address>, <float>)`.

Then take the signer key offline. Verify on Basescan: signer balance =
float, allowance = float, and `hub.nonces(signer) == 0`.

## 7. Allocate the prize (founder)

**First — verify AXM's transfer behavior empirically.** AXM's source
is not verified on Basescan, so do not assume it is a plain ERC-20.
Before allocating anything: from the founder wallet, send a small
amount (e.g. 10 AXM) to a second founder-controlled wallet on Base
mainnet and compare received vs sent. Record both numbers in the
ceremony log.

- Received == sent: proceed.
- Received != sent (fee-on-transfer, or the transfer fails): **STOP.**
  Do not allocate. A taxed token would also silently short the winner
  on every vesting release while the contract's accounting claims full
  payment — the allocation amount and release accounting must be
  re-thought before launch, not discovered on the winner's first
  release.

Then, from the founder wallet, transfer **exactly 25,000 AXM** to the
mainnet `SealPrizeVesting` address from step 5. Exactly once, exactly
that amount: `beginVesting` snapshots the balance as the prize, and
tokens sent after vesting begins are not releasable.

Verify: `AXM.balanceOf(vesting) == 25000 * 10^18` and
`vesting.begun() == false`.

(For the Sepolia rehearsal pair, repeat with 25,000 rehearsal tokens to
the Sepolia vesting address.)

## 8. Pre-launch test matrix (against the deployed Sepolia pair)

Run the repo suite locally first (must be 20/20):

```bash
~/.venvs/sincor2/bin/python -m pytest --confcutdir=tests/pytest \
  tests/pytest/test_seal_challenge_vault.py -q
```

Then against the deployed instances, from a scratch wallet. **Sign
test envelopes ONLY with the scratch wallet's key.** Never sign any
envelope with the challenge signer key — a test envelope signed by the
signer key IS a winning claim (see standing rules).

1. A garbage-signature attempt through `vault.attempt(...)` reverts
   with `InvalidSealSignature`; the tx appears in the feed as REJECTED.
2. A wrong-buyer envelope reverts `NotChallengeEnvelope`.
3. `vault.pause()` from the guardian emits `ChallengePaused`; attempts
   revert; `unpause()` restores. (This is the public safety stop —
   rehearse it before you need it.)
4. Feed dry-run per `feed-spec.md`: the page reads `SealSettled` /
   `ChallengeBroken` from the deployed addresses and shows UNBROKEN.

Do NOT rehearse a full win on the production pair — a latched claim is
a real claim. The win path is covered by the local suite and, if wanted,
by a second throwaway pair deployment.

## 9. Fill the launch package

From the two manifests, fill every `[PENDING]` field in the launch
folder (`rules.md`, `page-copy.md`, `announce.md`):

- SealChallengeVault address (Sepolia manifest)
- SincorSettlementHub address (Sepolia manifest) — the rules pin the
  win definition to `SealSettled` emitted by *this* Hub; the address
  goes everywhere the vault's does
- Designated challenge signer address (step 1)
- Vesting contract address (mainnet manifest) — labeled **Base
  mainnet** in the copy; there are two vesting contracts after this
  ceremony (Sepolia rehearsal + mainnet prize lock) and filling this
  field from the wrong manifest points winners at a testnet-token
  contract
- Challenge end date (step 1)

Confirm the prize allocation from step 7 once more on-chain.

**Re-verify the premise at publish time** (it was last checked in
step 6, possibly days ago):

- `hub.nonces(signer) == 0` — still. If it is not 0, **STOP**: an
  envelope has been signed with the signer key, the premise is already
  broken, and publishing would announce a challenge that is already
  lost. Do not publish; escalate to the founder and the committee.
- The signer's USDC allowance to the Hub is still exactly the float.
- `vault.challengeDeadline()` equals the published end date exactly
  (unix seconds).

Only then remove the DO-NOT-PUBLISH banners.

## 10. Publish

Publish `page-copy.md` (challenge page + feed) and post `announce.md`
per its cadence. The challenge is live when the page is up and the
feed shows UNBROKEN with the prize line reading "25,000 AXM —
allocated, vesting terms in the rules".

## 11. Begin the prize vesting (mainnet — ONLY after a confirmed win)

This step does not exist until a claim is confirmed. It is the most
dangerous transaction in the launch: `beginVesting` snapshots the
vesting contract's **current** balance as the prize, sets the
beneficiary **forever**, and can never be undone or corrected. There
is no amount check in the contract — this procedure is the check. Run
it exactly in this order; every failed check is a hard stop.

**Preconditions — all must hold:**

1. The Sepolia vault shows the claim confirmed (`WinConfirmed` /
   state `Broken` after `confirmWin`), **and** the committee's
   adjudication receipt is published. For a direct-Hub claim, the
   receipt must cite the settlement transaction hash, confirmation
   that the `SealSettled` log's emitter is the pinned Hub address,
   and the envelope digest recomputed from that transaction's
   calldata (rules.md, Adjudication). No receipt, no begin.
2. **Same session, immediately before the call**, re-check on Base
   mainnet:
   - `vesting.begun() == false`
   - `AXM.balanceOf(vesting) == 25000 * 10^18` — **exactly**. Any
     other balance — dust sent by a stranger, a shortfall, a stray
     extra transfer — is a hard stop, not a rounding note: beginning
     vesting on a wrong balance locks that wrong amount in as the
     prize forever, and the real allocation strands behind it.
3. **Beneficiary from the chain, never from chat or a screenshot:**
   the `provider` in the `SealSettled` event (equivalently the winner
   in `ChallengeBroken`) on Base Sepolia. A **second person**
   independently verifies that address against the event on Basescan
   before the call. The beneficiary can never be corrected after this
   call; a transcription error or a lookalike address sends the
   entire prize vesting to the wrong address, permanently.

**Call** (actor: the committee multisig, the vesting operator):

```
SealPrizeVesting.beginVesting(<beneficiary from check 3>)
```

**Verify after the call:** the `VestingBegun` event on Basescan names
the same beneficiary and `totalPrize == 25000 * 10^18`. Then publish
the WinConfirmed announcement with the committee receipt and this
transaction's hash.

**Deadline / no-claim case — name the actor.** If the challenge ends
with no valid claim, withdrawing the mainnet prize allocation is an
**operator** action: the committee multisig calls
`SealPrizeVesting.reclaimTo(<founder>)`. Say this plainly wherever the
withdrawal is announced. Note well: the Sepolia vault's
`reclaimPrize()` is a **no-op in production wiring** (the Sepolia
vault's vesting is `address(0)`) — it will succeed on-chain and move
nothing. A successful `reclaimPrize` transaction is NOT evidence the
25,000 AXM came back; only the multisig's `reclaimTo` on mainnet moves
it. The same applies to any pre-latch reclaim: on mainnet, the
operator's key is the only key that can move the allocation.

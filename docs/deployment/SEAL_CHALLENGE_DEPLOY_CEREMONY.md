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
  fresh, keep it offline after setup.
- Guardian = the audit committee address. It is a single key for now —
  never represent adjudication as decentralized.
- Compliance checkpoint prints at every pre-flight; read it every time.
- Hardware-wallet device provenance: buy any hardware wallet direct from
  the manufacturer only — never a reseller, marketplace, or secondhand.
  Generate the seed on the device itself; never import a pre-supplied seed.

## 1. Prepare

```bash
git checkout xioix/seal-challenge-vault   # or main, once merged
export DEPLOYER_PRIVATE_KEY=0x...         # fresh, gas-only wallet
export SEAL_GUARDIAN=0x...                # audit committee address
export SEAL_FOUNDER=0x...                 # founder address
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
forge script script/DeploySettlementHub.s.sol

export SEAL_HUB=<hub address from the Hub run>
export SEAL_AXM=<test AXM / mock token address on Base Sepolia for rehearsal>
forge script script/DeploySealChallenge.s.sol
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

## 5. Deploy the prize vesting (Base mainnet — where the real AXM lives)

The challenge runs on testnet; the prize token is the real AXM
(rules.md). The prize lock therefore deploys on Base mainnet, operated
by the audit committee, which starts vesting under its published
receipt when a win is confirmed on Sepolia.

```bash
export SEAL_DEPLOY_MODE=vesting-only
export SEAL_AXM=<real AXM address on Base>   # double-check against TOKEN_CANON.json
SEAL_WRITE_MANIFEST=true forge script script/DeploySealChallenge.s.sol \
  --rpc-url https://mainnet.base.org --broadcast --private-key $DEPLOYER_PRIVATE_KEY
```

Expected: vesting deployed, `operator == SEAL_GUARDIAN`, manifest at
`onchain/deployments/base-8453-seal-prize-vesting.json`. Record the
address — it fills the `[PENDING: vesting contract address]` in rules.md.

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

From the founder wallet, transfer **exactly 25,000 AXM** to the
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

Then against the deployed instances, from a scratch wallet:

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
- Designated challenge signer address (step 1)
- Vesting contract address (mainnet manifest)
- Challenge end date (step 1)

Confirm the prize allocation from step 7 once more on-chain. Only then
remove the DO-NOT-PUBLISH banners.

## 10. Publish

Publish `page-copy.md` (challenge page + feed) and post `announce.md`
per its cadence. The challenge is live when the page is up and the
feed shows UNBROKEN with the prize line reading "25,000 AXM —
allocated, vesting terms in the rules".

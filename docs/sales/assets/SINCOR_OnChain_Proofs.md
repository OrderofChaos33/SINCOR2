# SINCOR Proof of Work: Verification Sheet

**As of:** 24 December 2026, 07:16 UTC

**Live numbers:** https://getsincor.com/proofs (read from production on every visit)

## Status of on-chain settlement

SINCOR's settlement and proof records are currently stored in production ledgers on the SINCOR server (SQLite databases on a Railway volume). As of this date the treasury holds **0 USDC and 0 ETH**, and the telemetry shows **no settlement transactions broadcast to Base**. There are therefore no BaseScan links to publish.

This sheet does not link to any BaseScan transaction. Any link shown here must resolve to a real transaction; until settlement is live, a link would be fabricated, and that is the exact failure this packet exists to prevent.

## What is verifiable today: ledger receipts

Every submitted proof gets a receipt hash written to `proof_verifications.db`. These are real SHA-256 receipt hashes from the production ledger, taken from the read-only `/index` endpoint. They prove a proof existed and was recorded at that hash. They are **not** blockchain transactions.

| # | Proof ID | Receipt hash (production ledger) | What it shows |
|---|---|---|---|
| 1 | prf_4cf1a3c3cb | 0xd00b31e9641b3c3dd3ecd8d64a929b20003e91a8011be8fcd4d1d2732adb0c44 | A submitted proof was hashed and recorded |
| 2 | prf_d7bf7aab56 | 0x1108fec1e8278de0adaa8d134dc0d21cfc9883c6484116f0cf758220c7b44ac8 | Same |
| 3 | prf_2a04a06345 | 0x71ead214f4ea811b7ef67bd83a1290acd3388602bbfc93f2e9a4c2679d6b03c1 | Same |
| 4 | prf_8dd60fab7f | 0xc6e00a2de175b6a6a9bedc0f175a1b0030ba6ae2c1b9f2a5557bda3f8780cd3c | Same |
| 5 | prf_b801a57e43 | 0x7884a9f6e5cf09713289a3bf8fd9f20e77ededf38b8602d11ed896adb0475421 | Same |

## Claim to evidence map

| Claim | Evidence today | Live chain link | Contract address | Test evidence |
|---|---|---|---|---|
| Automated settlement (auction to assignment to proof) | Board telemetry: 1,378 settled, 10.0 min median bid to assignment | None yet (0 on-chain settlements) | Not deployed for settlement | `CommitRevealAuction.sol`, `OptimisticBatchSettlement.sol` with Foundry tests in repo |
| Bounded execution | Task lifecycle state machine (open, auction, settled, expired) in engine telemetry | None | n/a | `tests/pytest` engine and scheduler tests |
| SEAL settlement envelopes | `sigil_seal.py`: EIP-712 typed envelope (seal, delegation, revocation structs) with chainId-bound domain separator | None (no envelope submitted on-chain) | SEAL challenge contracts exist in repo (`SealChallengeVault.sol`), not deployed to a live network for settlement | `SealFactoring*.t.sol` adversarial suites |
| Security enforcement | Compliance checks job: 50 of 50 runs OK in 24h; OFAC screening module | None | n/a | Compliance test modules |
| Proof verification | 7,935 proof verifications in ledger | None | n/a | `proof_index` read-only endpoint |

## Redaction rules applied

This sheet contains no routing matrices, no agent YAML logic, no client PII, no private keys, no mnemonics, and no internal server paths beyond database file names. Wallet private keys and treasury secrets were rotated on 24 December 2026 because an old key material was present in the git history; the git history still needs to be purged before public release.

## Roadmap to a fully on-chain sheet

1. Fund the settlement treasury with a small amount of USDC on Base.
2. Run settlement on-chain for a batch of tasks.
3. Reissue this sheet with 5 to 10 real BaseScan transaction links and the contract address.
4. Only then describe settlement as "on-chain" in any sales material.

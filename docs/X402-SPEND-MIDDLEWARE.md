# Outbound sincor-x402 Machine-Spend Middleware

`src/sincor2/x402_spend.py` — the buyer-side spend pipeline for swarm
agents (Captain Directive Phase 2). It wraps `sincor2.x402_buyer` and
adds the gates the buyer alone does not carry.

## Pipeline (fail-closed at every step)

1. **Parse** the 402 challenge (buyer parser). Malformed challenge,
   unsupported asset/network → refuse, no signature.
2. **TOA positive-carry gate** — pay only when
   `Expected_Value * P(Success) > Inference_Cost + Base_Gas + 500_bps_Fee`
   (fee = 5% of the payment amount; comparison is strict, break-even
   does not clear).
3. **SEAL-style envelope** — per-tx cap + daily cap, enforced
   client-side against the durable spent-proof store before signing.
4. **Live flag** — `SINCOR_X402_SPEND_ENABLED` (default off). The CDP
   facilitator credential is not yet wired in production; with the
   flag off, no signature is produced and no payment is attempted.
5. **Sign** via the injected buyer signer. Keys never enter this
   module; custody stays with the caller.
6. **Facilitator settle** — `POST {SINCOR_X402_FACILITATOR_URL}/verify`
   then `/settle` (standard x402 facilitator API; CDP JWT auth from
   `CDP_API_KEY_ID` / `CDP_API_KEY_SECRET` only for the allowlisted
   HTTPS CDP host; env values are never logged).
7. **Settlement verification** — `pending` is NOT paid. Settle must
   report success with a transaction hash AND the injected
   settlement verifier must confirm (receipt / on-chain) before the
   resource is re-requested as paid.
8. **Spent proof** — every attempt that reached the facilitator writes
   a durable record (`settled_verified` / `settlement_unverified`)
   to a LockedJsonStore; only verified records count toward the
   daily cap total.

## Configuration (env names; values never logged)

| Name | Meaning | Default |
|---|---|---|
| `SINCOR_X402_FACILITATOR_URL` | Facilitator base URL | unset |
| `SINCOR_X402_SPEND_ENABLED` | `1` enables the live path | off |
| `SINCOR_X402_SPEND_PER_TX_CAP_USD` | Envelope per-tx cap | 0.10 |
| `SINCOR_X402_SPEND_DAILY_CAP_USD` | Envelope daily cap | 1.00 |
| `CDP_API_KEY_ID` / `CDP_API_KEY_SECRET` | CDP facilitator auth | unset |

`sincor2.x402_spend.spend_configured()` returns a presence-only
readiness snapshot (which names are set — never values).

## Status

Built + unit/integration-tested against a mock facilitator
(`tests/test_x402_spend.py`). NOT live: activation waits on the
founder-created CDP facilitator key, the Railway env vars above, a
funded agent wallet, and the founder merge/deploy gate.

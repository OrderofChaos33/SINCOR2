# Quickstart — test the x402 A2A flow in 5 minutes

**What do I run first?** This, from the repo root:

```bash
pip install ./packages/sincor-x402
python packages/sincor-x402/examples/quickstart_live.py
```

No browser, no account, no API key, no funds. The script walks the
live API on getsincor.com through the whole loop — discovery, the 402
challenge (that challenge is the quote), and, when you configure a
payer wallet, one paid call and its settlement receipt. Steps 1–2
below are free. Step 3 costs $0.01 and has one real prerequisite,
stated in step 3.

You need Python 3.10 or newer (the package's `requires-python`).

## Step 1 — Discovery (free)

```bash
curl https://getsincor.com/api/x402
```

One JSON document lists every paid call with its price, asset,
network, and payTo:

| Call | Price | Input |
|---|---|---|
| `GET /api/x402/sanctions-screen` | $0.01 USDC | `?address=0x…` |
| `GET /api/x402/kya-trust-score` | $0.02 USDC | `?agent_id=…` or `?wallet=0x…` |
| `GET /api/x402/contract-report` | — | listed for honesty: not available, answers 404, never charged |

The example script prints the same document as its step 1.

## Step 2 — The 402 challenge (free)

Call a paid endpoint with no payment header:

```bash
curl -i "https://getsincor.com/api/x402/sanctions-screen?address=0x09E2891432827D8835d2E9b83B25e2a5ba9612Ac"
```

You get `402` and the server's own terms:

```json
{"x402Version": 1, "error": "payment_required",
 "accepts": [{"scheme": "exact", "network": "base",
              "maxAmountRequired": "10000",
              "asset": "0x833589fCD6eDb6E08f4c7C32D4f71b54bdA02913",
              "payTo": "0x09E2891432827D8835d2E9b83B25e2a5ba9612Ac",
              "maxTimeoutSeconds": 120, "resource": "/api/x402/sanctions-screen",
              "description": "…", "mimeType": "application/json",
              "extra": {"name": "USD Coin", "version": "2"}}]}
```

`maxAmountRequired` is in atomic units: `10000` = $0.01 USDC. These
terms are the quote. A buyer checks them against its own caps before
it signs anything — that check is step 3's first move.

Bad input never reaches the payment step: a malformed address is a
400, an agent with no KYA record is a 404, a stale sanctions snapshot
is a 503 — all before payment, all uncharged. The server computes the
answer first and settles only when the answer is in hand
(`src/sincor2/x402_trust_api.py`).

## Step 3 — One paid call ($0.01)

One real prerequisite: a payer wallet holding a few cents of USDC on
Base.

```bash
pip install "sincor-x402[hub]"        # adds eth-account, the signer dependency
export SINCOR_X402_PAYER_KEY=0x…      # that wallet's private key
python packages/sincor-x402/examples/quickstart_live.py
```

The script now runs the paid call through the package's buyer client,
`sincor_x402.VerifiedBuyer` (`src/sincor_x402/buyer.py`):

1. It fetches the challenge and checks it against its caps: a per-call
   cap (`max_payment_usd`, default $1.00) and a per-payee velocity cap
   (`VelocityCap`, default 5 payments / $1.00 per 60 s). A challenge
   over a cap is refused unsigned — no payment exists.
2. It signs one EIP-3009 USDC authorization. The key never enters the
   package: the signer is a callable you inject, built in the example
   from the env var.
3. It retries the call with the `X-PAYMENT` header. The server
   verifies and settles through a facilitator (default PayAI; the
   facilitator broadcasts and pays the gas), then returns the answer
   with the receipt in the body and in the `X-PAYMENT-RESPONSE`
   header:

```json
"settlement": {"success": true, "transaction": "0x…",
               "network": "base", "payer": "0x…"}
```

4. The script calls the same `instruction_id` again. The buyer
   returns the recorded outcome from its journal and signs nothing —
   the run prints `signatures created: 1` after both calls.

## What makes unattended payment safe here

These are properties of the code above, not promises:

- **USDC, not AXM.** This rail settles in USDC on Base
  (`0x833589fCD6eDb6E08f4c7C32D4f71b54bdA02913`). A buyer needs no
  platform token and pays no gas — the facilitator broadcasts.
- **Spend caps before signing.** Per-call cap plus per-payee velocity
  cap, both checked before a signature exists
  (`VerifiedBuyer._build_signed_payload`, `VelocityCap`).
- **One payment per instruction.** `instruction_id` is the unit of
  work. The buyer journals it durably (file-backed, claim persisted
  before signing), so retries, restarts, and duplicate calls resend
  the same signed authorization or return the recorded outcome —
  never a second payment. Reusing an id with a different request
  raises `IdempotencyConflict`; an ambiguous paid response locks the
  instruction instead of risking a double-pay (`AmbiguousPayment`).
- **One answer per authorization, server-side.** The server consumes
  each payment's canonical reference exactly once; a replayed
  authorization gets a 409 (`src/sincor2/x402_trust_api.py`). On
  chain, the EIP-3009 nonce is single-use as a backstop.
- **Verifiable receipt.** Every paid answer carries the settlement
  transaction hash, network, and payer — checkable on any Base
  explorer.
- **The server doesn't trust your echo.** If a payment payload claims
  accepted terms, the server matches them against its own `accepts[]`
  on scheme, network, amount, asset, payTo, and timeout, and always
  hands the facilitator its own requirement object.

## Use the buyer in your own code

```python
from sincor_x402 import VerifiedBuyer

buyer = VerifiedBuyer(wallet_address, signer_fn)  # signer_fn signs EIP-712 typed data
out = buyer.fetch(
    "https://getsincor.com/api/x402/kya-trust-score?agent_id=…",
    instruction_id="job-123", method="GET")
print(out["data"])   # the answer, with its "settlement" receipt
```

`fetch` defaults to POST for wrapped endpoints; the live trust-data
calls are GET, so pass `method="GET"`. Keys stay with your signer —
see `examples/quickstart_live.py` for an eth-account signer.

Point the example at your own deployment with
`SINCOR_X402_BASE_URL`. The other env vars are documented at the top
of the script.

## Scope, stated plainly

This quickstart exercises the platform's live trust-data API — that
surface is production. This package also contains an escrow wrapper
(402 → escrow → verify → release) whose platform side is a labelled
local reference implementation, not a live service; the README's
"Honesty first" section draws that line in full. Nothing in this
package deploys a contract or moves funds by itself.

#!/usr/bin/env python3
"""Quickstart: run the live SINCOR x402 flow end to end, no browser.

    python examples/quickstart_live.py

Step 1 (discovery) and step 2 (the 402 challenge — the quote) are free
and need no wallet and no funds. Step 3 (one paid call) runs only when
SINCOR_X402_PAYER_KEY is set; see QUICKSTART.md for the one real
prerequisite (a payer wallet holding a few cents of USDC on Base).

Environment:
    SINCOR_X402_BASE_URL       default https://getsincor.com
    SINCOR_X402_SCREEN_ADDRESS address to sanctions-screen in step 2/3
                               (default: the API's own payTo, from
                               the discovery document)
    SINCOR_X402_PAYER_KEY      hex private key of the payer wallet;
                               setting it enables the paid step
    SINCOR_X402_INSTRUCTION_ID idempotency id for the paid call
                               (default quickstart-sanctions-screen-1)
    SINCOR_X402_JOURNAL_PATH   buyer journal path (default: the
                               package's durable per-user journal)

The paid step goes through sincor_x402.VerifiedBuyer, the package's
buyer client: it checks the challenge against its caps before signing,
signs exactly one EIP-3009 authorization per instruction_id, and a
repeat call with the same instruction_id returns the recorded outcome
without signing again. This script never handles a key itself — the
signer is built here from the env var and injected into the buyer.
"""
from __future__ import annotations

import json
import os
import sys
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any, Callable, Optional

# Runnable from a clone with no install: fall back to the package's src
# tree when sincor_x402 is not importable (e.g. no pip install yet).
try:
    import sincor_x402  # noqa: F401
except ImportError:
    sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "src"))

from sincor_x402 import VerifiedBuyer  # noqa: E402

# transport(method, url, body, headers) -> (status, headers, raw_bytes),
# the same callable shape VerifiedBuyer accepts.
TransportFn = Callable[[str, str, Optional[dict], dict], tuple]

DEFAULT_BASE_URL = "https://getsincor.com"
DISCOVERY_PATH = "/api/x402"
SANCTIONS_PATH = "/api/x402/sanctions-screen"


class ExampleError(Exception):
    """A step of the quickstart did not do what the doc says it does."""


def http_transport(method: str, url: str, body: Optional[dict],
                   headers: dict) -> tuple:
    data = json.dumps(body).encode() if body is not None else None
    req = urllib.request.Request(url, data=data, method=method.upper(),
                                 headers=headers)
    if body is not None:
        req.add_header("Content-Type", "application/json")
    try:
        with urllib.request.urlopen(req, timeout=30) as resp:
            return resp.status, dict(resp.headers), resp.read()
    except urllib.error.HTTPError as exc:
        return exc.code, dict(exc.headers or {}), exc.read()


def _get_json(transport: TransportFn, url: str) -> tuple[int, dict]:
    status, _, raw = transport("GET", url, None, {})
    try:
        parsed = json.loads(raw or b"{}")
    except ValueError as exc:
        raise ExampleError(f"GET {url} returned non-JSON (status "
                           f"{status})") from exc
    if not isinstance(parsed, dict):
        raise ExampleError(f"GET {url} returned a non-object JSON body")
    return status, parsed


def discover(transport: TransportFn, base_url: str) -> dict:
    """Step 1: the free discovery document (GET /api/x402)."""
    status, doc = _get_json(transport, base_url.rstrip("/") + DISCOVERY_PATH)
    if status != 200:
        raise ExampleError(f"discovery returned {status}, expected 200")
    return doc


def fetch_challenge(transport: TransportFn, url: str) -> dict:
    """Step 2: call a paid endpoint with no payment header and return
    the server's own terms (accepts[0]) from the 402 challenge. This
    challenge is the quote: price, asset, network, payTo, timeout."""
    status, body = _get_json(transport, url)
    if status != 402:
        raise ExampleError(f"unpaid call returned {status}, expected 402")
    accepts = body.get("accepts")
    if not isinstance(accepts, list) or not accepts:
        raise ExampleError("402 body carries no accepts[] terms")
    return accepts[0]


def usd(atomic: Any) -> str:
    return f"${int(atomic) / 1_000_000:.2f}"


def make_signer(private_key: str):
    """Build (address, signer_fn) for VerifiedBuyer from a hex key.

    eth_account is only needed for this step; it ships in the
    package's [hub] extra. The key is read from the environment by
    main() and never printed or stored by this script.
    """
    try:
        from eth_account import Account
        from eth_account.messages import encode_typed_data
    except ImportError as exc:
        raise ExampleError(
            "the paid step needs eth_account: "
            'pip install "sincor-x402[hub]"') from exc
    account = Account.from_key(private_key)

    def signer_fn(typed_data: dict) -> str:
        signed = account.sign_message(encode_typed_data(
            full_message=typed_data))
        sig = signed.signature.hex()
        return sig if sig.startswith("0x") else "0x" + sig

    return account.address, signer_fn


def paid_call(*, transport: TransportFn, url: str, payer_key: str,
              instruction_id: str,
              journal_path: Optional[str]) -> dict:
    """Step 3: one paid call through VerifiedBuyer, then the same call
    again — the second returns the recorded outcome and signs nothing.
    Returns {"outcome", "replayed", "signatures_created"}."""
    address, signer_fn = make_signer(payer_key)
    buyer = VerifiedBuyer(address, signer_fn, transport=transport,
                          journal_path=journal_path)
    outcome = buyer.fetch(url, instruction_id=instruction_id,
                          method="GET")
    replayed = buyer.fetch(url, instruction_id=instruction_id,
                           method="GET")
    return {"outcome": outcome, "replayed": replayed,
            "signatures_created": buyer.signatures_created}


def main(argv=None, *, transport: Optional[TransportFn] = None,
         environ: Optional[dict] = None) -> int:
    environ = os.environ if environ is None else environ
    transport = transport or http_transport
    base_url = (environ.get("SINCOR_X402_BASE_URL") or DEFAULT_BASE_URL)
    base_url = base_url.rstrip("/")

    print("Step 1 — discovery (free, no wallet)")
    doc = discover(transport, base_url)
    print(f"  {doc.get('name')} on {doc.get('network')} "
          f"(chain {doc.get('chain_id')})")
    print(f"  asset {doc.get('asset_symbol')} {doc.get('asset')}")
    print(f"  payTo {doc.get('payTo')}")
    for res in doc.get("resources", []):
        if res.get("available"):
            print(f"  {res['method']} {res['path']} — "
                  f"{usd(res['amount_atomic'])} USDC")
        else:
            print(f"  {res['method']} {res['path']} — not available, "
                  "never charged")

    screen_address = (environ.get("SINCOR_X402_SCREEN_ADDRESS")
                      or doc.get("payTo") or "")
    if not screen_address:
        raise ExampleError("discovery document has no payTo to screen; "
                           "set SINCOR_X402_SCREEN_ADDRESS")
    screen_url = f"{base_url}{SANCTIONS_PATH}?address={screen_address}"

    print("\nStep 2 — the 402 challenge (free, no wallet)")
    print(f"  GET {screen_url}")
    req = fetch_challenge(transport, screen_url)
    print(f"  quote: {usd(req['maxAmountRequired'])} USDC "
          f"(maxAmountRequired {req['maxAmountRequired']} atomic)")
    print(f"  scheme {req.get('scheme')}, network {req.get('network')}, "
          f"asset {req.get('asset')}")
    print(f"  payTo {req.get('payTo')}, "
          f"maxTimeoutSeconds {req.get('maxTimeoutSeconds')}")

    payer_key = (environ.get("SINCOR_X402_PAYER_KEY") or "").strip()
    if not payer_key:
        print("\nStep 3 — one paid call (skipped: no payer configured)")
        print("  One real prerequisite: a payer wallet holding a few "
              "cents of USDC on Base.")
        print("  Set SINCOR_X402_PAYER_KEY to that wallet's private "
              "key and re-run; the call above settles for "
              f"{usd(req['maxAmountRequired'])} and prints the "
              "settlement receipt.")
        return 0

    instruction_id = (environ.get("SINCOR_X402_INSTRUCTION_ID")
                      or "quickstart-sanctions-screen-1")
    journal_path = environ.get("SINCOR_X402_JOURNAL_PATH") or None
    print("\nStep 3 — one paid call (VerifiedBuyer)")
    result = paid_call(transport=transport, url=screen_url,
                       payer_key=payer_key,
                       instruction_id=instruction_id,
                       journal_path=journal_path)
    outcome = result["outcome"]
    print(f"  paid: {outcome.get('paid')}")
    print(f"  answer: {json.dumps(outcome.get('data'), sort_keys=True)}")
    receipt = (outcome.get("data") or {}).get("settlement") or {}
    if receipt:
        print(f"  settlement receipt: success={receipt.get('success')} "
              f"transaction={receipt.get('transaction')} "
              f"network={receipt.get('network')} "
              f"payer={receipt.get('payer')}")
    print(f"  signatures created: {result['signatures_created']}")
    print(f"  same instruction_id called again -> recorded outcome "
          f"returned, paid={result['replayed'].get('paid')}, "
          "no second signature, no second payment")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

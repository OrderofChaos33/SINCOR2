"""Wiring tests for examples/quickstart_live.py — the QUICKSTART's
runnable example. A fake transport plays the live trust-data API's
verified shapes (discovery document, 402 challenge, paid answer with
the settlement receipt merged in — all copied from
src/sincor2/x402_trust_api.py). No network, no funds, no real keys:
the signer is a counting stub, and the one test that exercises the
real eth_account signer path signs locally with a public test key.
"""
import importlib.util
import json
from pathlib import Path

import pytest

from sincor_x402.types import USDC_BASE_ADDRESS

EXAMPLE_PATH = (Path(__file__).resolve().parent.parent
                / "examples" / "quickstart_live.py")
spec = importlib.util.spec_from_file_location("quickstart_live",
                                              EXAMPLE_PATH)
quickstart = importlib.util.module_from_spec(spec)
spec.loader.exec_module(quickstart)

BASE = "https://getsincor.com"
TREASURY = "0x09E2891432827D8835d2E9b83B25e2a5ba9612Ac"
SCREENED = TREASURY
TX_HASH = "0x" + "cd" * 32

REQUIREMENT = {
    "scheme": "exact",
    "network": "base",
    "maxAmountRequired": "10000",
    "asset": USDC_BASE_ADDRESS,
    "payTo": TREASURY,
    "maxTimeoutSeconds": 120,
    "resource": "/api/x402/sanctions-screen",
    "description": "Pre-transaction OFAC SDN sanctions check",
    "mimeType": "application/json",
    "extra": {"name": "USD Coin", "version": "2"},
}

DISCOVERY = {
    "x402Version": 1,
    "name": "SINCOR trust-data API",
    "network": "base",
    "network_caip2": "eip155:8453",
    "chain_id": 8453,
    "asset": USDC_BASE_ADDRESS,
    "asset_symbol": "USDC",
    "payTo": TREASURY,
    "payment": {"header": "X-PAYMENT"},
    "resources": [
        {"id": "sanctions-screen", "method": "GET",
         "path": "/api/x402/sanctions-screen", "available": True,
         "price_usdc": "0.01", "amount_atomic": "10000",
         "asset": USDC_BASE_ADDRESS, "network": "base",
         "payTo": TREASURY, "scheme": "exact"},
        {"id": "kya-trust-score", "method": "GET",
         "path": "/api/x402/kya-trust-score", "available": True,
         "price_usdc": "0.02", "amount_atomic": "20000",
         "asset": USDC_BASE_ADDRESS, "network": "base",
         "payTo": TREASURY, "scheme": "exact"},
        {"id": "contract-security-report", "method": "GET",
         "path": "/api/x402/contract-report", "available": False},
    ],
}

CHALLENGE = {"x402Version": 1, "error": "payment_required",
             "accepts": [REQUIREMENT]}

PAID_ANSWER = {
    "ok": True,
    "address": SCREENED,
    "flagged": False,
    "settlement": {"success": True, "transaction": TX_HASH,
                   "network": "base", "payer": "0x" + "11" * 20},
}


def _raw(obj) -> bytes:
    return json.dumps(obj).encode()


class FakeTransport:
    """Plays the live API: discovery 200, unpaid paid-route 402,
    X-PAYMENT-carrying paid-route 200 with the receipt merged in."""

    def __init__(self):
        self.calls = []

    def __call__(self, method, url, body, headers):
        self.calls.append((method, url, headers))
        if url == BASE + "/api/x402":
            return 200, {}, _raw(DISCOVERY)
        if url.startswith(BASE + "/api/x402/sanctions-screen"):
            if "X-PAYMENT" in headers:
                return 200, {}, _raw(PAID_ANSWER)
            return 402, {}, _raw(CHALLENGE)
        raise AssertionError(f"unexpected URL {url}")


class CountingSigner:
    def __init__(self):
        self.calls = 0

    def __call__(self, typed_data):
        self.calls += 1
        return "0x" + "ab" * 65


def test_discover_parses_the_live_document_shape():
    transport = FakeTransport()
    doc = quickstart.discover(transport, BASE)
    assert doc["payTo"] == TREASURY
    assert doc["asset"] == USDC_BASE_ADDRESS
    priced = {r["id"]: r for r in doc["resources"] if r["available"]}
    assert priced["sanctions-screen"]["amount_atomic"] == "10000"
    assert priced["kya-trust-score"]["amount_atomic"] == "20000"
    assert transport.calls == [("GET", BASE + "/api/x402", {})]


def test_fetch_challenge_returns_the_servers_own_terms():
    transport = FakeTransport()
    url = BASE + f"/api/x402/sanctions-screen?address={SCREENED}"
    req = quickstart.fetch_challenge(transport, url)
    assert req["scheme"] == "exact"
    assert req["network"] == "base"
    assert req["maxAmountRequired"] == "10000"
    assert req["asset"] == USDC_BASE_ADDRESS
    assert req["payTo"] == TREASURY


def test_fetch_challenge_rejects_a_non_402_reply():
    def ok_transport(method, url, body, headers):
        return 200, {}, _raw({"ok": True})

    with pytest.raises(quickstart.ExampleError):
        quickstart.fetch_challenge(ok_transport, BASE + "/api/x402")


def test_paid_call_signs_once_and_replays_from_the_journal(monkeypatch):
    signer = CountingSigner()
    monkeypatch.setattr(
        quickstart, "make_signer",
        lambda key: ("0x" + "11" * 20, signer))
    transport = FakeTransport()
    url = BASE + f"/api/x402/sanctions-screen?address={SCREENED}"
    result = quickstart.paid_call(
        transport=transport, url=url, payer_key="0x" + "00" * 32,
        instruction_id="quickstart-test-1", journal_path=":memory:")
    assert result["signatures_created"] == 1
    assert signer.calls == 1
    outcome = result["outcome"]
    assert outcome["ok"] is True and outcome["paid"] is True
    assert outcome["data"]["settlement"]["transaction"] == TX_HASH
    # The example's second fetch of the same instruction returned the
    # recorded outcome — no second signature, no second payment.
    assert result["replayed"] == outcome


def test_main_zero_funds_path_runs_discovery_and_challenge(capsys):
    transport = FakeTransport()
    rc = quickstart.main(transport=transport, environ={})
    assert rc == 0
    out = capsys.readouterr().out
    assert "Step 1" in out and "Step 2" in out and "Step 3" in out
    assert "0.01" in out  # the quote from the server's own terms
    assert "SINCOR_X402_PAYER_KEY" in out  # names the one prerequisite
    # Zero funds means zero payment attempts: no X-PAYMENT ever sent.
    assert all("X-PAYMENT" not in headers
               for _, _, headers in transport.calls)


def test_make_signer_round_trip_with_a_public_test_key():
    pytest.importorskip("eth_account")
    # Hardhat account #0 — a public, worthless, well-known test key.
    key = ("0xac0974bec39a17e36ba4a6b4d238ff944bacb478cbed5efcae"
           "784d7bf4f2ff80")
    address, signer_fn = quickstart.make_signer(key)
    assert address == "0xf39Fd6e51aad88F6F4ce6aB8827279cffFb92266"
    typed_data = {
        "types": {"TransferWithAuthorization": [
            {"name": "from", "type": "address"},
            {"name": "to", "type": "address"},
            {"name": "value", "type": "uint256"},
            {"name": "validAfter", "type": "uint256"},
            {"name": "validBefore", "type": "uint256"},
            {"name": "nonce", "type": "bytes32"}]},
        "domain": {"name": "USD Coin", "version": "2", "chainId": 8453,
                   "verifyingContract": USDC_BASE_ADDRESS},
        "primaryType": "TransferWithAuthorization",
        "message": {"from": address, "to": TREASURY, "value": 10000,
                    "validAfter": 0, "validBefore": 9999999999,
                    "nonce": "0x" + "00" * 32},
    }
    signature = signer_fn(typed_data)
    assert signature.startswith("0x") and len(signature) == 132

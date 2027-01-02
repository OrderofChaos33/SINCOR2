"""x402 contract-screen resource — tests.

Mirrors tests/pytest/test_x402_trust_api.py (MockFacilitator,
payment-header shape, synthetic OFAC snapshot seam). The chain seam
(sincor2.x402_contract_screen._eth_get_code) is substituted per test
— the production implementation delegates to lane3's Base RPC
helper, which tests must never call for real.

Covered: discovery at $0.25 with the report stub still unavailable;
unpaid → 402; clean contract → grade clear; sanctions-flagged →
flagged; EOA → caution; RPC failure → caution with chain_checks
unavailable; malformed address → 400 uncharged; stale snapshot →
503 uncharged; replay → 409 with a single settle.
"""
from __future__ import annotations

import base64
import datetime
import json

import pytest
from flask import Flask

import sincor2.sanctions_screen as ss
import sincor2.x402_contract_screen as cs
from sincor2.x402_trust_api import (
    USDC_BASE,
    SettleResult,
    VerifyResult,
    attach_x402_trust_api,
)

PAY_TO = "0x09E2891432827D8835d2E9b83B25e2a5ba9612Ac"
PAYER = "0x1111111111111111111111111111111111111111"
MOCK_TX = "0x" + "12" * 32

FLAGGED = "0x252a8bd2319d8a555b872990601221b3a2053bce"
CLEAN = "0x000000000000000000000000000000000000dEaD"
PRICE = 250000  # $0.25


class MockFacilitator:
    def __init__(self) -> None:
        self.verify_calls = 0
        self.settle_calls = 0
        self.force_invalid = False
        self.force_settle_fail = False

    def verify(self, payment_payload, payment_requirements):
        self.verify_calls += 1
        auth = (payment_payload.get("payload") or {}).get("authorization") or {}
        ok = (
            not self.force_invalid
            and int(auth.get("value", 0))
            >= int(payment_requirements["maxAmountRequired"])
            and str(auth.get("to", "")).lower()
            == str(payment_requirements["payTo"]).lower()
        )
        return VerifyResult(
            is_valid=ok,
            payer=str(auth.get("from", "")),
            invalid_reason="" if ok else "invalid_amount_or_payto",
        )

    def settle(self, payment_payload, payment_requirements):
        self.settle_calls += 1
        auth = (payment_payload.get("payload") or {}).get("authorization") or {}
        if self.force_settle_fail:
            return SettleResult(
                success=False, error_reason="settlement_reverted")
        return SettleResult(
            success=True, transaction=MOCK_TX,
            payer=str(auth.get("from", "")))


def _payment_header(*, amount: int, nonce: int = 1, pay_to: str = PAY_TO,
                    claimed_amount: int | None = None) -> str:
    auth = {
        "from": PAYER,
        "to": pay_to,
        "value": str(amount),
        "validAfter": "0",
        "validBefore": "9999999999",
        "nonce": "0x" + f"{nonce:064x}",
    }
    payload = {
        "x402Version": 1,
        "scheme": "exact",
        "network": "base",
        "payload": {
            "signature": "0x" + "ab" * 65,
            "authorization": auth,
        },
        "accepted": {
            "scheme": "exact",
            "network": "base",
            "maxAmountRequired": str(
                amount if claimed_amount is None else claimed_amount),
            "asset": USDC_BASE,
            "payTo": pay_to,
            "maxTimeoutSeconds": 120,
        },
    }
    return base64.b64encode(json.dumps(payload).encode()).decode()


def _snapshot(fetched_at: str) -> dict:
    return {
        "source": "OFAC SDN (test fixture)",
        "source_url": "https://example.invalid/sdn.xml",
        "publication_date": "2026-10-21",
        "fetched_at": fetched_at,
        "entry_count": 1,
        "record_count": 1,
        "entries": [{
            "uid": "99999",
            "name": "TEST, Listed",
            "type": "individual",
            "programs": ["CYBER2"],
            "digital_currency_addresses": [
                {"currency": "ETH", "address": FLAGGED},
            ],
        }],
    }


@pytest.fixture()
def facilitator():
    return MockFacilitator()


@pytest.fixture()
def client(facilitator):
    app = Flask(__name__)
    attach_x402_trust_api(app, facilitator=facilitator, pay_to=PAY_TO)
    return app.test_client()


@pytest.fixture()
def fresh_snapshot(monkeypatch):
    now = datetime.datetime.now(datetime.timezone.utc).isoformat()
    snap = _snapshot(now)
    monkeypatch.setattr(ss, "load_screen_snapshot", lambda: snap)
    return snap


@pytest.fixture()
def stale_snapshot(monkeypatch):
    old = (datetime.datetime.now(datetime.timezone.utc)
           - datetime.timedelta(days=7)).isoformat()
    snap = _snapshot(old)
    monkeypatch.setattr(ss, "load_screen_snapshot", lambda: snap)
    return snap


@pytest.fixture()
def contract_code(monkeypatch):
    monkeypatch.setattr(cs, "_eth_get_code", lambda address: "0x6080604052")


@pytest.fixture()
def eoa_code(monkeypatch):
    monkeypatch.setattr(cs, "_eth_get_code", lambda address: "0x")


@pytest.fixture()
def rpc_down(monkeypatch):
    monkeypatch.setattr(cs, "_eth_get_code", lambda address: None)


class TestDiscovery:
    def test_discovery_lists_contract_screen(self, client):
        doc = client.get("/api/x402").get_json()
        by_id = {r["id"]: r for r in doc["resources"]}
        entry = by_id["contract-screen"]
        assert entry["available"] is True
        assert entry["method"] == "GET"
        assert entry["path"] == "/api/x402/contracts/screen"
        assert entry["amount_atomic"] == "250000"
        assert entry["price_usdc"] == "0.25"
        # The full-report stub is unbacked, so it is excluded from
        # the discoverable set entirely (Lane K2).
        assert "contract-security-report" not in by_id


class TestContractScreen:
    def test_unpaid_is_402_facilitator_untouched(
            self, client, facilitator, fresh_snapshot, contract_code):
        resp = client.get(f"/api/x402/contracts/screen?address={CLEAN}")
        assert resp.status_code == 402
        assert resp.get_json()["accepts"][0]["amount"] == "250000"
        assert facilitator.verify_calls == 0
        assert facilitator.settle_calls == 0

    def test_paid_clean_contract_clear(
            self, client, facilitator, fresh_snapshot, contract_code):
        resp = client.get(
            f"/api/x402/contracts/screen?address={CLEAN}",
            headers={"X-PAYMENT": _payment_header(amount=PRICE)})
        assert resp.status_code == 200
        body = resp.get_json()
        assert body["screen"] is True
        assert body["not_an_audit"] is True
        assert body["grade"] == "clear"
        assert body["is_contract"] is True
        assert body["chain_checks"] == "ok"
        assert body["checks"]["sanctions"] == "clean"
        assert body["checks"]["deployer"] == "not_checked"
        assert body["deployer"] is None
        assert facilitator.settle_calls == 1

    def test_paid_flagged_address(
            self, client, facilitator, fresh_snapshot, contract_code):
        resp = client.get(
            f"/api/x402/contracts/screen?address={FLAGGED}",
            headers={"X-PAYMENT": _payment_header(amount=PRICE)})
        assert resp.status_code == 200
        body = resp.get_json()
        assert body["grade"] == "flagged"
        assert body["sanctions"]["verdict"] == "flagged"
        assert body["sanctions"]["match"] is not None
        assert facilitator.settle_calls == 1

    def test_paid_eoa_caution(
            self, client, facilitator, fresh_snapshot, eoa_code):
        resp = client.get(
            f"/api/x402/contracts/screen?address={CLEAN}",
            headers={"X-PAYMENT": _payment_header(amount=PRICE)})
        assert resp.status_code == 200
        body = resp.get_json()
        assert body["grade"] == "caution"
        assert body["is_contract"] is False
        assert facilitator.settle_calls == 1

    def test_paid_rpc_down_caution(
            self, client, facilitator, fresh_snapshot, rpc_down):
        resp = client.get(
            f"/api/x402/contracts/screen?address={CLEAN}",
            headers={"X-PAYMENT": _payment_header(amount=PRICE)})
        assert resp.status_code == 200
        body = resp.get_json()
        assert body["grade"] == "caution"
        assert body["chain_checks"] == "unavailable"
        assert body["is_contract"] is None
        assert facilitator.settle_calls == 1

    def test_malformed_address_400_uncharged(self, client, facilitator):
        resp = client.get(
            "/api/x402/contracts/screen?address=not-an-address",
            headers={"X-PAYMENT": _payment_header(amount=PRICE)})
        assert resp.status_code == 400
        assert facilitator.verify_calls == 0
        assert facilitator.settle_calls == 0

    def test_stale_snapshot_503_uncharged(
            self, client, facilitator, stale_snapshot, contract_code):
        resp = client.get(
            f"/api/x402/contracts/screen?address={CLEAN}",
            headers={"X-PAYMENT": _payment_header(amount=PRICE)})
        assert resp.status_code == 503
        assert facilitator.verify_calls == 0
        assert facilitator.settle_calls == 0

    def test_replay_409_single_settle(
            self, client, facilitator, fresh_snapshot, contract_code):
        header = _payment_header(amount=PRICE, nonce=21)
        first = client.get(
            f"/api/x402/contracts/screen?address={CLEAN}",
            headers={"X-PAYMENT": header})
        assert first.status_code == 200
        second = client.get(
            f"/api/x402/contracts/screen?address={CLEAN}",
            headers={"X-PAYMENT": header})
        assert second.status_code == 409
        assert facilitator.settle_calls == 1

"""x402 settlement-proof resource — tests.

Mirrors tests/pytest/test_x402_trust_api.py (MockFacilitator,
payment-header shape). The store under test is the REAL in-process
Fabric (sincor2.a2a_inbound.Fabric): the fixture swaps the singleton
for a fresh instance and seeds task records in the exact field shape
sincor2.a2a_inbound_market.create_task writes, with the settlement
fields written exactly as that module's settlement path writes them
(state/payout_axm/settled_at/payout_tx). The endpoint's read path —
the unit under test — is entirely real.

Covered: discovery at $0.02; unpaid → 402; paid settled task → the
record's real fields; paid open task → settled:false with its real
state and no fabricated settlement fields; settlement_id matched
against proof_id; unknown id → 404 uncharged; no params → 400
uncharged; replay → 409 with a single settle.
"""
from __future__ import annotations

import base64
import json

import pytest
from flask import Flask

import sincor2.a2a_inbound as a2a
from sincor2.x402_trust_api import (
    USDC_BASE,
    SettleResult,
    VerifyResult,
    attach_x402_trust_api,
)

PAY_TO = "0x09E2891432827D8835d2E9b83B25e2a5ba9612Ac"
PAYER = "0x1111111111111111111111111111111111111111"
MOCK_TX = "0x" + "12" * 32
PAYOUT_TX = "0x" + "34" * 32
PRICE = 20000  # $0.02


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


def _task(task_id: str, **over) -> dict:
    task = {
        "task_id": task_id,
        "skill": "audit",
        "tags": ["audit"],
        "bounty_axm": 1.5,
        "title": None,
        "description": None,
        "requires_merit": False,
        "state": "open",
        "created_at": 1700000000000,
        "auction_closes_at": None,
        "sealed": False,
        "poster_id": "poster-1",
        "commit_deadline": None,
        "reveal_deadline": None,
        "listing_expires_at": 1700003600000,
        "seed_key": None,
        "auto_refresh": False,
        "assigned_to": None,
        "winner_score": None,
        "winning_bid_axm": None,
        "time_est_ms": None,
        "proof_id": None,
        "payout_axm": None,
    }
    task.update(over)
    return task


SETTLED_TASK = _task(
    "tsk_settled001",
    state="settled",
    assigned_to="agent-winner",
    winner_score=0.9,
    winning_bid_axm=1.25,
    proof_id="prf_abc1234567",
    payout_axm=1.25,
    settled_at=1700000100000,
    payout_tx=PAYOUT_TX,
)
OPEN_TASK = _task("tsk_open001")


@pytest.fixture()
def facilitator():
    return MockFacilitator()


@pytest.fixture()
def client(facilitator):
    app = Flask(__name__)
    attach_x402_trust_api(app, facilitator=facilitator, pay_to=PAY_TO)
    return app.test_client()


@pytest.fixture()
def fabric(monkeypatch):
    fresh = a2a.Fabric()
    with fresh.lock:
        fresh.tasks[SETTLED_TASK["task_id"]] = dict(SETTLED_TASK)
        fresh.tasks[OPEN_TASK["task_id"]] = dict(OPEN_TASK)
    monkeypatch.setattr(a2a, "get_fabric", lambda: fresh)
    return fresh


class TestDiscovery:
    def test_discovery_lists_settlement_proof(self, client):
        doc = client.get("/api/x402").get_json()
        by_id = {r["id"]: r for r in doc["resources"]}
        entry = by_id["settlement-proof"]
        assert entry["available"] is True
        assert entry["method"] == "GET"
        assert entry["path"] == "/api/x402/settlements/proof"
        assert entry["amount_atomic"] == "20000"
        assert entry["price_usdc"] == "0.02"


class TestSettlementProof:
    def test_unpaid_is_402_facilitator_untouched(
            self, client, facilitator, fabric):
        resp = client.get(
            "/api/x402/settlements/proof?task_id=tsk_settled001")
        assert resp.status_code == 402
        assert resp.get_json()["accepts"][0]["maxAmountRequired"] == "20000"
        assert facilitator.verify_calls == 0
        assert facilitator.settle_calls == 0

    def test_paid_settled_task(self, client, facilitator, fabric):
        resp = client.get(
            "/api/x402/settlements/proof?task_id=tsk_settled001",
            headers={"X-PAYMENT": _payment_header(amount=PRICE)})
        assert resp.status_code == 200
        body = resp.get_json()
        assert body["ok"] is True
        assert body["resource"] == "settlement-proof"
        assert body["matched_by"] == "task_id"
        assert body["settled"] is True
        assert body["status"] == "settled"
        assert body["poster"] == "poster-1"
        assert body["winner"] == "agent-winner"
        assert body["winning_bid_axm"] == 1.25
        assert body["payout_axm"] == 1.25
        assert body["settled_at_ms"] == 1700000100000
        assert body["proof_id"] == "prf_abc1234567"
        assert body["payout_broadcast"] is True
        assert body["payout_tx"] == PAYOUT_TX
        assert body["settlement"]["transaction"] == MOCK_TX
        assert facilitator.settle_calls == 1

    def test_paid_by_settlement_id(self, client, facilitator, fabric):
        resp = client.get(
            "/api/x402/settlements/proof?settlement_id=prf_abc1234567",
            headers={"X-PAYMENT": _payment_header(amount=PRICE)})
        assert resp.status_code == 200
        body = resp.get_json()
        assert body["task_id"] == "tsk_settled001"
        assert body["matched_by"] == "proof_id"
        assert facilitator.settle_calls == 1

    def test_paid_open_task_not_settled(self, client, facilitator, fabric):
        resp = client.get(
            "/api/x402/settlements/proof?task_id=tsk_open001",
            headers={"X-PAYMENT": _payment_header(amount=PRICE)})
        assert resp.status_code == 200
        body = resp.get_json()
        assert body["settled"] is False
        assert body["status"] == "open"
        assert "payout_axm" not in body
        assert "settled_at_ms" not in body
        assert facilitator.settle_calls == 1

    def test_unknown_task_404_uncharged(self, client, facilitator, fabric):
        resp = client.get(
            "/api/x402/settlements/proof?task_id=tsk_nope",
            headers={"X-PAYMENT": _payment_header(amount=PRICE)})
        assert resp.status_code == 404
        assert resp.get_json()["error"] == "task_not_found"
        assert facilitator.verify_calls == 0
        assert facilitator.settle_calls == 0

    def test_no_params_400_uncharged(self, client, facilitator, fabric):
        resp = client.get(
            "/api/x402/settlements/proof",
            headers={"X-PAYMENT": _payment_header(amount=PRICE)})
        assert resp.status_code == 400
        assert facilitator.verify_calls == 0
        assert facilitator.settle_calls == 0

    def test_replay_409_single_settle(self, client, facilitator, fabric):
        header = _payment_header(amount=PRICE, nonce=11)
        first = client.get(
            "/api/x402/settlements/proof?task_id=tsk_settled001",
            headers={"X-PAYMENT": header})
        assert first.status_code == 200
        second = client.get(
            "/api/x402/settlements/proof?task_id=tsk_settled001",
            headers={"X-PAYMENT": header})
        assert second.status_code == 409
        assert facilitator.settle_calls == 1

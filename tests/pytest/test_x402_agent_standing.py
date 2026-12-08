"""x402 agent-standing resource — tests.

Mirrors tests/pytest/test_x402_trust_api.py: the same MockFacilitator
and payment-header shape, and the same real-store seeding (KYA
registry, StakeLedger, ReputationLedger) for the known-agent cases.

Covered: discovery lists the resource at $0.02; unpaid → 402 with the
facilitator untouched; paid known agent → the record's real standing;
paid revoked agent → status revoked; unknown agent → 404 uncharged;
missing params → 400 uncharged; replay → 409 with a single settle.
"""
from __future__ import annotations

import base64
import json
import time

import pytest
from flask import Flask

import sincor2.kya_trust_score as kts
from sincor2.a2a_integration import ReputationLedger
from sincor2.kya.registry import KYARegistry, MIN_STAKE_WEI
from sincor2.onchain.stake_ledger import StakeLedger
from sincor2.x402_trust_api import (
    USDC_BASE,
    SettleResult,
    VerifyResult,
    attach_x402_trust_api,
)

PAY_TO = "0x09E2891432827D8835d2E9b83B25e2a5ba9612Ac"
PAYER = "0x1111111111111111111111111111111111111111"
MOCK_TX = "0x" + "12" * 32

AGENT = "agent-veteran"
WALLET = "0x2222222222222222222222222222222222222222"
REVOKED_AGENT = "agent-revoked"
REVOKED_WALLET = "0x3333333333333333333333333333333333333333"
ONE_AXM = 10**18
DAY = 86400
PRICE = 20000  # $0.02 in atomic USDC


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


@pytest.fixture()
def facilitator():
    return MockFacilitator()


@pytest.fixture()
def client(facilitator):
    app = Flask(__name__)
    attach_x402_trust_api(app, facilitator=facilitator, pay_to=PAY_TO)
    return app.test_client()


@pytest.fixture()
def kya_stores(tmp_path, monkeypatch):
    """Seed the three real KYA stores (pattern: test_x402_trust_api)."""
    monkeypatch.setenv("SINCOR_DATA_DIR", str(tmp_path / "kya-data"))
    reg = KYARegistry()
    rec = reg.list_agent({"agent_id": AGENT, "wallet": WALLET})
    reg.bind(AGENT, WALLET)
    reg.apply_stake(rec["kya_id"], str(MIN_STAKE_WEI), "0xstake")
    reg.verify(rec["kya_id"])

    rrec = reg.list_agent(
        {"agent_id": REVOKED_AGENT, "wallet": REVOKED_WALLET})
    reg.revoke(rrec["kya_id"], "test revocation")

    ledger = StakeLedger(path=str(tmp_path / "stake.json"))
    ledger.deposit(AGENT, 20 * ONE_AXM)
    t0 = int(time.time()) - 90 * DAY
    posters = ["poster-1", "poster-2", "poster-3"]
    ledger.record_completion(AGENT, "task-0", poster_id=posters[0], at=t0)
    for i in range(1, 25):
        ledger.record_completion(
            AGENT, f"task-{i}", poster_id=posters[i % 3], at=t0 + 89 * DAY)

    rep = ReputationLedger(db_path=str(tmp_path / "rep.db"))
    for i in range(5):
        rep.record("wallet:" + WALLET, "skill-x", f"settle-{i}", ONE_AXM)

    monkeypatch.setattr(
        kts, "load_kya_record",
        lambda agent_id=None, wallet=None: reg.lookup(
            agent_id=agent_id, wallet=wallet))
    monkeypatch.setattr(
        kts, "load_stake_view",
        lambda agent_id, now=None: kts.stake_view_from_ledger(
            ledger, agent_id, now=now))
    monkeypatch.setattr(
        kts, "load_settlement_count",
        lambda agent_id=None, wallet=None: sum(
            rep.score(k) for k in kts.settlement_keys(agent_id, wallet)))
    return {"reg": reg, "ledger": ledger, "rep": rep}


class TestDiscovery:
    def test_discovery_lists_agent_standing(self, client):
        doc = client.get("/api/x402").get_json()
        by_id = {r["id"]: r for r in doc["resources"]}
        entry = by_id["agent-standing"]
        assert entry["available"] is True
        assert entry["method"] == "GET"
        assert entry["path"] == "/api/x402/agents/standing"
        assert entry["amount_atomic"] == "20000"
        assert entry["price_usdc"] == "0.02"


class TestAgentStanding:
    def test_unpaid_is_402_facilitator_untouched(
            self, client, facilitator, kya_stores):
        # A known agent has an answer ready, so an unpaid call meets
        # the 402 challenge (an UNKNOWN agent answers 404 first —
        # nothing to sell — exactly as the trust-score route behaves).
        resp = client.get(f"/api/x402/agents/standing?agent_id={AGENT}")
        assert resp.status_code == 402
        body = resp.get_json()
        assert body["error"] == "payment_required"
        assert body["accepts"][0]["maxAmountRequired"] == "20000"
        assert facilitator.verify_calls == 0
        assert facilitator.settle_calls == 0

    def test_paid_known_agent(self, client, facilitator, kya_stores):
        resp = client.get(
            f"/api/x402/agents/standing?agent_id={AGENT}",
            headers={"X-PAYMENT": _payment_header(amount=PRICE)})
        assert resp.status_code == 200
        body = resp.get_json()
        assert body["ok"] is True
        assert body["resource"] == "agent-standing"
        assert body["agent_id"] == AGENT
        assert body["wallet"] == WALLET
        assert body["registered"] is True
        assert body["registry_status"] == "verified"
        assert body["status"] == "active"
        assert body["verified"] is True
        assert body["stake"]["stake_axm_wei"] == str(MIN_STAKE_WEI)
        assert body["stake"]["ledger_view"]["deposited_wei"] == str(20 * ONE_AXM)
        assert body["settlements_count"] == 5
        assert isinstance(body["trust_score"], int)
        assert body["settlement"]["transaction"] == MOCK_TX
        assert facilitator.settle_calls == 1

    def test_paid_known_agent_by_wallet(self, client, facilitator, kya_stores):
        resp = client.get(
            f"/api/x402/agents/standing?wallet={WALLET}",
            headers={"X-PAYMENT": _payment_header(amount=PRICE)})
        assert resp.status_code == 200
        assert resp.get_json()["agent_id"] == AGENT
        assert facilitator.settle_calls == 1

    def test_paid_revoked_agent(self, client, facilitator, kya_stores):
        resp = client.get(
            f"/api/x402/agents/standing?agent_id={REVOKED_AGENT}",
            headers={"X-PAYMENT": _payment_header(amount=PRICE)})
        assert resp.status_code == 200
        body = resp.get_json()
        assert body["registry_status"] == "revoked"
        assert body["status"] == "revoked"
        assert facilitator.settle_calls == 1

    def test_unknown_agent_404_uncharged(self, client, facilitator, kya_stores):
        resp = client.get(
            "/api/x402/agents/standing?agent_id=agent-nobody",
            headers={"X-PAYMENT": _payment_header(amount=PRICE)})
        assert resp.status_code == 404
        assert resp.get_json()["error"] == "agent_unknown"
        assert facilitator.verify_calls == 0
        assert facilitator.settle_calls == 0

    def test_missing_params_400_uncharged(self, client, facilitator):
        resp = client.get(
            "/api/x402/agents/standing",
            headers={"X-PAYMENT": _payment_header(amount=PRICE)})
        assert resp.status_code == 400
        assert facilitator.verify_calls == 0
        assert facilitator.settle_calls == 0

    def test_replay_409_single_settle(self, client, facilitator, kya_stores):
        header = _payment_header(amount=PRICE, nonce=7)
        first = client.get(
            f"/api/x402/agents/standing?agent_id={AGENT}",
            headers={"X-PAYMENT": header})
        assert first.status_code == 200
        second = client.get(
            f"/api/x402/agents/standing?agent_id={AGENT}",
            headers={"X-PAYMENT": header})
        assert second.status_code == 409
        assert facilitator.settle_calls == 1

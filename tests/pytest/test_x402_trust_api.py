"""x402 trust-data API (InovTrust shape) — failing-first tests.

Covers the standard facilitator flow served by
``sincor2.x402_trust_api``:

- free ``GET /api/x402`` discovery document correctness;
- 402 challenge shape on an unpaid call (facilitator never touched);
- malformed input (400), no-data (404) and unavailable snapshot (503)
  are NEVER charged — the facilitator is not even called;
- the paid flow with a mock facilitator returns the real data plus the
  settlement transaction hash in the X-PAYMENT-RESPONSE header;
- a replayed authorization is rejected (409) and never settles twice;
- an underpaid / mismatched payment is rejected before settlement.

Data realness: the sanctions tests run the REAL
``sincor2.sanctions_screen`` against a synthetic-but-schema-true OFAC
snapshot injected through its loader seam; the KYA paid test seeds the
three REAL stores (KYA registry, stake ledger, reputation ledger)
exactly as tests/pytest/test_kya_trust_score.py does.
"""
from __future__ import annotations

import base64
import datetime
import json
import time

import pytest
from flask import Flask

import sincor2.kya_trust_score as kts
import sincor2.sanctions_screen as ss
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

FLAGGED = "0x252a8bd2319d8a555b872990601221b3a2053bce"
CLEAN = "0x000000000000000000000000000000000000dEaD"

AGENT = "agent-veteran"
WALLET = "0x2222222222222222222222222222222222222222"
ONE_AXM = 10**18
DAY = 86400


# ---------------------------------------------------------------------------
# Mock facilitator (the deliverable's test double for the facilitator
# client interface): verifies amount + payTo against the SERVER's
# requirements, settles with a fixed tx hash, counts every call.
# ---------------------------------------------------------------------------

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


# ---------------------------------------------------------------------------
# Fixtures
# ---------------------------------------------------------------------------

@pytest.fixture()
def facilitator():
    return MockFacilitator()


@pytest.fixture()
def client(facilitator):
    app = Flask(__name__)
    attach_x402_trust_api(app, facilitator=facilitator, pay_to=PAY_TO)
    return app.test_client()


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
def kya_stores(tmp_path, monkeypatch):
    """Seed the three real KYA stores (pattern: test_kya_trust_score)."""
    monkeypatch.setenv("SINCOR_DATA_DIR", str(tmp_path / "kya-data"))
    reg = KYARegistry()
    rec = reg.list_agent({"agent_id": AGENT, "wallet": WALLET})
    reg.bind(AGENT, WALLET)
    reg.apply_stake(rec["kya_id"], str(MIN_STAKE_WEI), "0xstake")
    reg.verify(rec["kya_id"])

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


# ---------------------------------------------------------------------------
# Discovery
# ---------------------------------------------------------------------------

class TestDiscovery:
    def test_discovery_document(self, client):
        resp = client.get("/api/x402")
        assert resp.status_code == 200
        doc = resp.get_json()
        assert doc["x402Version"] == 2
        assert doc["network"] == "base"
        assert doc["asset"] == USDC_BASE
        assert doc["payTo"] == PAY_TO
        by_id = {r["id"]: r for r in doc["resources"]}

        sanctions = by_id["sanctions-screen"]
        assert sanctions["available"] is True
        assert sanctions["method"] == "GET"
        assert sanctions["path"] == "/api/x402/sanctions-screen"
        assert sanctions["amount_atomic"] == "10000"
        assert sanctions["price_usdc"] == "0.01"
        assert sanctions["asset"] == USDC_BASE
        assert sanctions["network"] == "base"
        assert sanctions["payTo"] == PAY_TO
        assert "OFAC" in sanctions["backed_by"]

        kya = by_id["kya-trust-score"]
        assert kya["available"] is True
        assert kya["amount_atomic"] == "20000"
        assert kya["price_usdc"] == "0.02"
        assert "KYA registry" in kya["backed_by"]

        # contract-security-report is deliberately NOT in the
        # discoverable set: it has no backing analyzer, and an
        # unbacked entry would fail Bazaar schema validation.
        assert "contract-security-report" not in by_id


# ---------------------------------------------------------------------------
# Sanctions screen
# ---------------------------------------------------------------------------

class TestSanctionsScreen:
    def test_unpaid_call_returns_402_shape(self, client, facilitator,
                                            fresh_snapshot):
        resp = client.get(f"/api/x402/sanctions-screen?address={CLEAN}")
        assert resp.status_code == 402
        body = resp.get_json()
        # v2 is the default challenge shape (Bazaar's version).
        assert body["x402Version"] == 2
        (accepts,) = body["accepts"]
        assert accepts["scheme"] == "exact"
        assert accepts["network"] == "eip155:8453"
        assert accepts["amount"] == "10000"
        assert accepts["asset"] == USDC_BASE
        assert accepts["payTo"] == PAY_TO
        assert body["resource"]["url"] == "/api/x402/sanctions-screen"
        assert "bazaar" in body["extensions"]
        assert resp.headers.get("PAYMENT-REQUIRED")
        assert facilitator.verify_calls == 0
        assert facilitator.settle_calls == 0

    def test_unpaid_call_v1_shape_on_request(self, client, facilitator,
                                             fresh_snapshot):
        # Legacy clients keep working: ask for v1, get the v1 body.
        resp = client.get(
            f"/api/x402/sanctions-screen?address={CLEAN}",
            headers={"X-X402-Version": "1"})
        assert resp.status_code == 402
        body = resp.get_json()
        assert body["x402Version"] == 1
        (accepts,) = body["accepts"]
        assert accepts["network"] == "base"
        assert accepts["maxAmountRequired"] == "10000"
        assert facilitator.verify_calls == 0
        assert facilitator.settle_calls == 0

    def test_malformed_address_400_never_charged(self, client, facilitator,
                                                 fresh_snapshot):
        resp = client.get("/api/x402/sanctions-screen?address=0x123")
        assert resp.status_code == 400
        paid = client.get(
            "/api/x402/sanctions-screen?address=0x123",
            headers={"X-PAYMENT": _payment_header(amount=10000)})
        assert paid.status_code == 400
        assert facilitator.verify_calls == 0
        assert facilitator.settle_calls == 0

    def test_stale_snapshot_503_never_charged(self, client, facilitator,
                                              stale_snapshot):
        resp = client.get(
            f"/api/x402/sanctions-screen?address={CLEAN}",
            headers={"X-PAYMENT": _payment_header(amount=10000)})
        assert resp.status_code == 503
        assert resp.get_json()["error"] == "snapshot_stale"
        assert facilitator.verify_calls == 0
        assert facilitator.settle_calls == 0

    def test_paid_flow_returns_verdict_and_tx_header(self, client,
                                                     facilitator,
                                                     fresh_snapshot):
        resp = client.get(
            f"/api/x402/sanctions-screen?address={FLAGGED}",
            headers={"X-PAYMENT": _payment_header(amount=10000)})
        assert resp.status_code == 200
        body = resp.get_json()
        assert body["verdict"] == "flagged"
        assert body["match"]["uid"] == "99999"
        assert body["settlement"]["transaction"] == MOCK_TX
        header = resp.headers.get("X-PAYMENT-RESPONSE")
        assert header is not None
        decoded = json.loads(base64.b64decode(header))
        assert decoded["success"] is True
        assert decoded["transaction"] == MOCK_TX
        assert decoded["network"] == "base"
        assert facilitator.verify_calls == 1
        assert facilitator.settle_calls == 1

    def test_replayed_authorization_rejected_409(self, client, facilitator,
                                                 fresh_snapshot):
        header = _payment_header(amount=10000, nonce=7)
        first = client.get(
            f"/api/x402/sanctions-screen?address={CLEAN}",
            headers={"X-PAYMENT": header})
        assert first.status_code == 200
        second = client.get(
            f"/api/x402/sanctions-screen?address={CLEAN}",
            headers={"X-PAYMENT": header})
        assert second.status_code == 409
        assert facilitator.settle_calls == 1

    def test_underpayment_rejected_before_settle(self, client, facilitator,
                                                 fresh_snapshot):
        resp = client.get(
            f"/api/x402/sanctions-screen?address={CLEAN}",
            headers={"X-PAYMENT": _payment_header(amount=5000)})
        assert resp.status_code == 402
        assert facilitator.settle_calls == 0

    def test_claimed_terms_mismatch_rejected(self, client, facilitator,
                                             fresh_snapshot):
        resp = client.get(
            f"/api/x402/sanctions-screen?address={CLEAN}",
            headers={"X-PAYMENT": _payment_header(
                amount=10000, claimed_amount=1)})
        assert resp.status_code == 402
        assert resp.get_json()["error"] == "accepts_mismatch"
        assert facilitator.verify_calls == 0
        assert facilitator.settle_calls == 0


# ---------------------------------------------------------------------------
# KYA trust score
# ---------------------------------------------------------------------------

class TestKyaTrustScore:
    def test_unknown_agent_404_never_charged(self, client, facilitator,
                                             kya_stores):
        resp = client.get(
            "/api/x402/kya-trust-score?agent_id=agent-nobody",
            headers={"X-PAYMENT": _payment_header(amount=20000)})
        assert resp.status_code == 404
        assert facilitator.verify_calls == 0
        assert facilitator.settle_calls == 0

    def test_missing_input_400_never_charged(self, client, facilitator,
                                             kya_stores):
        resp = client.get(
            "/api/x402/kya-trust-score",
            headers={"X-PAYMENT": _payment_header(amount=20000)})
        assert resp.status_code == 400
        assert facilitator.verify_calls == 0
        assert facilitator.settle_calls == 0

    def test_paid_flow_returns_real_score(self, client, facilitator,
                                          kya_stores):
        resp = client.get(
            f"/api/x402/kya-trust-score?agent_id={AGENT}",
            headers={"X-PAYMENT": _payment_header(amount=20000, nonce=3)})
        assert resp.status_code == 200
        body = resp.get_json()
        assert body["status"] == "scored"
        assert isinstance(body["score"], int)
        assert body["components"]["identity"]["verified"] is True
        assert body["settlement"]["transaction"] == MOCK_TX
        assert facilitator.settle_calls == 1


# ---------------------------------------------------------------------------
# Hedge 547 — concurrent replay: the payment reference must be
# RESERVED before the handler (answer computation) executes, so one
# authorization buys at most one handler execution and one settlement,
# not merely one response.
# ---------------------------------------------------------------------------

class TestConcurrentReplay:
    def test_same_header_20x_concurrently_settles_once(
            self, facilitator, fresh_snapshot, monkeypatch):
        import threading

        from sincor2 import sanctions_screen as _ss

        executions = []
        real_serve = _ss.serve_sanctions_screen

        def counting_serve(args):
            executions.append(1)
            return real_serve(args)

        monkeypatch.setattr(_ss, "serve_sanctions_screen", counting_serve)

        app = Flask(__name__)
        attach_x402_trust_api(app, facilitator=facilitator, pay_to=PAY_TO)
        header = _payment_header(amount=10000, nonce=99)
        url = f"/api/x402/sanctions-screen?address={CLEAN}"
        statuses = []

        def run():
            resp = app.test_client().get(
                url, headers={"X-PAYMENT": header})
            statuses.append(resp.status_code)

        threads = [threading.Thread(target=run) for _ in range(20)]
        for t in threads:
            t.start()
        for t in threads:
            t.join(timeout=30)
        assert statuses.count(200) == 1
        assert statuses.count(409) == 19
        # The handler body ran at most once and exactly one settlement
        # was attempted — response-gating alone would let the handler
        # execute 20 times behind a single settled response.
        assert len(executions) == 1
        assert facilitator.verify_calls == 1
        assert facilitator.settle_calls == 1

    def test_unanswered_payment_is_not_consumed(self, client, facilitator,
                                                kya_stores):
        # A payment offered for a call with no answer (404) is RELEASED,
        # not consumed: the same authorization can still buy an answer
        # afterwards. (Guards the reserve-before-handler restructure:
        # reserving must never become charging for a non-answer.)
        header = _payment_header(amount=20000, nonce=42)
        missing = client.get(
            "/api/x402/kya-trust-score?agent_id=agent-nobody",
            headers={"X-PAYMENT": header})
        assert missing.status_code == 404
        ok = client.get(
            f"/api/x402/kya-trust-score?agent_id={AGENT}",
            headers={"X-PAYMENT": header})
        assert ok.status_code == 200
        assert facilitator.settle_calls == 1

    def test_failed_verification_releases_payment(self, client, facilitator,
                                                  fresh_snapshot):
        # A payment whose verification fails is released, not consumed:
        # the same authorization can be presented again.
        header = _payment_header(amount=10000, nonce=43)
        facilitator.force_invalid = True
        bad = client.get(
            f"/api/x402/sanctions-screen?address={CLEAN}",
            headers={"X-PAYMENT": header})
        assert bad.status_code == 402
        facilitator.force_invalid = False
        ok = client.get(
            f"/api/x402/sanctions-screen?address={CLEAN}",
            headers={"X-PAYMENT": header})
        assert ok.status_code == 200
        assert facilitator.settle_calls == 1


# ---------------------------------------------------------------------------
# Contract security report — honest stub (no automated analyzer exists)
# ---------------------------------------------------------------------------

class TestContractReportStub:
    def test_stub_404_never_charged(self, client, facilitator):
        resp = client.get(
            f"/api/x402/contract-report?address={CLEAN}",
            headers={"X-PAYMENT": _payment_header(amount=50000)})
        assert resp.status_code == 404
        assert resp.get_json()["error"] == "not_available"
        assert facilitator.verify_calls == 0
        assert facilitator.settle_calls == 0

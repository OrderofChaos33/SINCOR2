"""x402 payment-verdict API — tests for POST /api/x402/verdict ($0.05).

Mirrors tests/pytest/test_x402_trust_api.py: the same MockFacilitator
and _payment_header patterns, the same synthetic-but-schema-true OFAC
snapshot injected through the sanctions loader seam, and the same
real-store KYA seeding (registry + stake ledger + reputation ledger).

Verdict expectations (rule-based v1, sincor2.x402_verdict):

- clean sanctions + KYA-registered payer + no authorization record
  -> "allow", charged once;
- sanctions-flagged payee -> "block", still charged (an answer was
  computed);
- unknown payer -> "hold" (standing unknown is never a block);
- malformed input -> 400, facilitator never called, even paid;
- replayed payment header -> 409, settle still exactly once;
- a supplied authorization record is built and signed with the REAL
  fee_authorization helpers (demo_record / sign_record /
  synthetic_approvers): a valid record's signatures (EIP-712),
  expiry and treasury scope verify, and its single-use status is
  checked against the server-side SEAL registry (an isolated tmp
  registry in these tests), so it fully verifies and does not hold
  the verdict; with the registry disabled it falls back to the
  honesty contract — "unverifiable", verdict capped at "hold" with
  that reason stated; a tampered record is "invalid" and also holds.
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
from sincor2.onchain.fee_authorization import demo_record, sign_record
from sincor2.onchain.stake_ledger import StakeLedger
from sincor2.x402_trust_api import (
    USDC_BASE,
    SettleResult,
    VerifyResult,
    attach_x402_trust_api,
)

from fee_auth_test_helpers import synthetic_approvers

PAY_TO = "0x09E2891432827D8835d2E9b83B25e2a5ba9612Ac"
PAYER = "0x1111111111111111111111111111111111111111"
MOCK_TX = "0x" + "12" * 32

FLAGGED = "0x252a8bd2319d8a555b872990601221b3a2053bce"
CLEAN = "0x000000000000000000000000000000000000dEaD"

AGENT = "agent-veteran"
WALLET = "0x2222222222222222222222222222222222222222"
UNKNOWN_WALLET = "0x3333333333333333333333333333333333333333"
ONE_AXM = 10**18
DAY = 86400
PRICE = 50000


# ---------------------------------------------------------------------------
# Mock facilitator (copied pattern from test_x402_trust_api.py)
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
# Fixtures (mirroring test_x402_trust_api.py)
# ---------------------------------------------------------------------------

@pytest.fixture()
def facilitator():
    return MockFacilitator()


@pytest.fixture()
def client(facilitator):
    app = Flask(__name__)
    attach_x402_trust_api(app, facilitator=facilitator, pay_to=PAY_TO)
    return app.test_client()


@pytest.fixture(autouse=True)
def _seal_registry_env(tmp_path, monkeypatch):
    """Isolate the SEAL registry per test: the verdict's
    authorization-record check resolves its store from
    SEAL_REGISTRY_PATH, and no test may share state with another
    test — or with the operator's real registry file."""
    monkeypatch.setenv(
        "SEAL_REGISTRY_PATH", str(tmp_path / "seal-registry.json"))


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
    """Seed the three real KYA stores (pattern: test_x402_trust_api)."""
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


def _verdict_body(**overrides):
    body = {
        "payer_wallet": WALLET,
        "payee_wallet": CLEAN,
        "amount": 125.0,
        "purpose": "test payment",
    }
    body.update(overrides)
    return body


def _paid_post(client, body, nonce=1):
    return client.post(
        "/api/x402/verdict", json=body,
        headers={"X-PAYMENT": _payment_header(amount=PRICE, nonce=nonce)})


# ---------------------------------------------------------------------------
# Discovery
# ---------------------------------------------------------------------------

class TestDiscovery:
    def test_discovery_lists_payment_verdict(self, client):
        resp = client.get("/api/x402")
        assert resp.status_code == 200
        by_id = {r["id"]: r for r in resp.get_json()["resources"]}
        verdict = by_id["payment-verdict"]
        assert verdict["available"] is True
        assert verdict["method"] == "POST"
        assert verdict["path"] == "/api/x402/verdict"
        assert verdict["amount_atomic"] == "50000"
        assert verdict["price_usdc"] == "0.05"
        assert verdict["asset"] == USDC_BASE
        assert verdict["network"] == "base"
        assert verdict["payTo"] == PAY_TO


# ---------------------------------------------------------------------------
# Verdict flow
# ---------------------------------------------------------------------------

class TestVerdictFlow:
    def test_unpaid_call_402_facilitator_never_called(
            self, client, facilitator, fresh_snapshot, kya_stores):
        resp = client.post("/api/x402/verdict", json=_verdict_body())
        assert resp.status_code == 402
        body = resp.get_json()
        assert body["x402Version"] == 2
        (accepts,) = body["accepts"]
        assert accepts["amount"] == "50000"
        assert accepts["payTo"] == PAY_TO
        assert facilitator.verify_calls == 0
        assert facilitator.settle_calls == 0

    def test_paid_clean_verdict_allow_settles_once(
            self, client, facilitator, fresh_snapshot, kya_stores):
        resp = _paid_post(client, _verdict_body())
        assert resp.status_code == 200
        body = resp.get_json()
        assert body["ok"] is True
        assert body["resource"] == "payment-verdict"
        assert body["verdict"] == "allow"
        assert body["checks"]["sanctions_payer"] == "clean"
        assert body["checks"]["sanctions_payee"] == "clean"
        assert body["checks"]["payer_kya"] == "verified"
        assert body["checks"]["authorization_record"] == "not_supplied"
        assert body["settlement"]["transaction"] == MOCK_TX
        # verdict_id is a sha256 hash stamp, 64 hex chars.
        assert len(body["verdict_id"]) == 64
        int(body["verdict_id"], 16)
        assert body["issued_at"]
        assert facilitator.verify_calls == 1
        assert facilitator.settle_calls == 1

    def test_paid_flagged_payee_block_still_charged(
            self, client, facilitator, fresh_snapshot, kya_stores):
        resp = _paid_post(client, _verdict_body(payee_wallet=FLAGGED))
        assert resp.status_code == 200
        body = resp.get_json()
        assert body["verdict"] == "block"
        assert body["checks"]["sanctions_payee"] == "flagged"
        assert any("OFAC" in r for r in body["reasons"])
        assert facilitator.settle_calls == 1

    def test_paid_flagged_payer_block(
            self, client, facilitator, fresh_snapshot, kya_stores):
        resp = _paid_post(client, _verdict_body(payer_wallet=FLAGGED))
        assert resp.status_code == 200
        body = resp.get_json()
        assert body["verdict"] == "block"
        assert body["checks"]["sanctions_payer"] == "flagged"
        assert facilitator.settle_calls == 1

    def test_paid_unknown_payer_hold(
            self, client, facilitator, fresh_snapshot, kya_stores):
        resp = _paid_post(
            client, _verdict_body(payer_wallet=UNKNOWN_WALLET))
        assert resp.status_code == 200
        body = resp.get_json()
        assert body["verdict"] == "hold"
        assert body["checks"]["payer_kya"] == "unknown"
        assert "payer not KYA-registered: standing unknown" in body["reasons"]
        assert facilitator.settle_calls == 1

    def test_stale_snapshot_503_never_charged(
            self, client, facilitator, stale_snapshot, kya_stores):
        resp = _paid_post(client, _verdict_body())
        assert resp.status_code == 503
        assert resp.get_json()["error"] == "snapshot_stale"
        assert facilitator.verify_calls == 0
        assert facilitator.settle_calls == 0

    def test_replayed_payment_header_409_settle_once_total(
            self, client, facilitator, fresh_snapshot, kya_stores):
        header = _payment_header(amount=PRICE, nonce=7)
        first = client.post(
            "/api/x402/verdict", json=_verdict_body(),
            headers={"X-PAYMENT": header})
        assert first.status_code == 200
        second = client.post(
            "/api/x402/verdict", json=_verdict_body(),
            headers={"X-PAYMENT": header})
        assert second.status_code == 409
        assert facilitator.settle_calls == 1


# ---------------------------------------------------------------------------
# Malformed input — 400, never charged, even with a payment header
# ---------------------------------------------------------------------------

class TestValidation:
    @pytest.mark.parametrize("overrides", [
        {"payee_wallet": "0x123"},            # not an EVM address
        {"payee_wallet": ""},                 # missing payee
        {"amount": None},                     # missing amount
        {"amount": -5},                       # not positive
        {"amount": "not-a-number"},           # not a number
        {"payer_wallet": "", "payer_agent_id": ""},  # no payer id
    ])
    def test_malformed_input_400_never_charged(
            self, client, facilitator, fresh_snapshot, kya_stores,
            overrides):
        resp = _paid_post(client, _verdict_body(**overrides))
        assert resp.status_code == 400
        assert resp.get_json()["ok"] is False
        assert facilitator.verify_calls == 0
        assert facilitator.settle_calls == 0

    def test_non_json_body_400_never_charged(
            self, client, facilitator, fresh_snapshot, kya_stores):
        resp = client.post(
            "/api/x402/verdict", data="this is not json",
            content_type="text/plain",
            headers={"X-PAYMENT": _payment_header(amount=PRICE)})
        assert resp.status_code == 400
        assert facilitator.verify_calls == 0
        assert facilitator.settle_calls == 0


# ---------------------------------------------------------------------------
# Authorization record — real fee_authorization helpers
# ---------------------------------------------------------------------------

def _auth_payload(*, tamper: bool = False) -> dict:
    """A real record via demo_record, signed via sign_record with the
    synthetic approvers; treasury = the payee (CLEAN) so the payment
    destination is inside the record's scope."""
    approvers = synthetic_approvers(2)
    record = demo_record(
        chain_id=8453,
        token_in=CLEAN,
        token_out=PAY_TO,
        treasury=CLEAN,
        approvers=approvers,
        quorum=2,
    )
    signatures = [sign_record(record, a) for a in approvers]
    if tamper:
        # Flip the amount cap AFTER signing: the signatures no longer
        # cover the canonical record.
        fields = record.canonical_dict()
        fields["max_wei_per_run"] = record.max_wei_per_run + 1
        return {"record": fields, "signatures": signatures}
    return {"record": record.canonical_dict(), "signatures": signatures}


class TestAuthorizationRecord:
    def test_valid_record_fully_verified_allows(
            self, client, facilitator, fresh_snapshot, kya_stores):
        resp = _paid_post(
            client, _verdict_body(authorization_record=_auth_payload()))
        assert resp.status_code == 200
        body = resp.get_json()
        # Signatures (EIP-712), expiry, treasury scope AND the
        # server-side registry's single-use answer all verify: the
        # record no longer holds the verdict on its own.
        assert body["verdict"] == "allow"
        assert body["checks"]["authorization_record"] == "verified"
        assert any("single-use status checked against the server-side "
                   "SEAL registry" in r for r in body["reasons"])
        assert body["reason_code"] is None
        assert facilitator.settle_calls == 1

    def test_valid_record_holds_when_registry_disabled(
            self, client, facilitator, fresh_snapshot, kya_stores,
            monkeypatch):
        # The pre-registry honesty position, preserved: with the
        # store disabled the record is unverifiable overall and the
        # verdict caps at hold, with the reason stated.
        monkeypatch.setenv("SEAL_REGISTRY_PATH", "off")
        resp = _paid_post(
            client, _verdict_body(authorization_record=_auth_payload()))
        assert resp.status_code == 200
        body = resp.get_json()
        assert body["verdict"] == "hold"
        assert body["checks"]["authorization_record"] == "unverifiable"
        assert any("single-use status not checked" in r
                   for r in body["reasons"])
        assert facilitator.settle_calls == 1

    def test_tampered_record_invalid_and_holds(
            self, client, facilitator, fresh_snapshot, kya_stores):
        resp = _paid_post(
            client,
            _verdict_body(authorization_record=_auth_payload(tamper=True)))
        assert resp.status_code == 200
        body = resp.get_json()
        assert body["verdict"] == "hold"
        assert body["checks"]["authorization_record"] == "invalid"
        assert any("verification failed" in r for r in body["reasons"])
        assert facilitator.settle_calls == 1


# ---------------------------------------------------------------------------
# Structured reason codes (founder spec, 2026-12-06): cold-start
# unknowns (UNREGISTERED_ENTITY) must be distinguishable from real
# check hits (SANCTIONS_HIT / ACTIVE_RISK_FLAG) in one field.
# ---------------------------------------------------------------------------

def _expired_auth_payload() -> dict:
    approvers = synthetic_approvers(2)
    record = demo_record(
        chain_id=8453,
        token_in=CLEAN,
        token_out=PAY_TO,
        treasury=CLEAN,
        approvers=approvers,
        quorum=2,
        ttl_secs=60,
        now=int(time.time()) - 7200,
    )
    signatures = [sign_record(record, a) for a in approvers]
    return {"record": record.canonical_dict(), "signatures": signatures}


class TestReasonCodes:
    def test_unregistered_payer_is_unregistered_entity(
            self, client, facilitator, fresh_snapshot, kya_stores):
        resp = _paid_post(client, _verdict_body(
            payer_wallet="", payer_agent_id="ghost-agent"))
        body = resp.get_json()
        assert body["verdict"] == "hold"
        assert body["reason_code"] == "UNREGISTERED_ENTITY"

    def test_flagged_payee_is_sanctions_hit(
            self, client, facilitator, fresh_snapshot, kya_stores):
        resp = _paid_post(client, _verdict_body(payee_wallet=FLAGGED))
        body = resp.get_json()
        assert body["verdict"] == "block"
        assert body["reason_code"] == "SANCTIONS_HIT"

    def test_revoked_payer_is_active_risk_flag(
            self, client, facilitator, fresh_snapshot, kya_stores):
        reg = kya_stores["reg"]
        kya_id = reg.lookup(agent_id=AGENT)["kya_id"]
        reg.revoke(kya_id, "reason-code test")
        resp = _paid_post(client, _verdict_body())
        body = resp.get_json()
        assert body["verdict"] == "block"
        assert body["reason_code"] == "ACTIVE_RISK_FLAG"

    def test_tampered_record_is_active_risk_flag(
            self, client, facilitator, fresh_snapshot, kya_stores):
        resp = _paid_post(client, _verdict_body(
            authorization_record=_auth_payload(tamper=True)))
        body = resp.get_json()
        assert body["verdict"] == "hold"
        assert body["reason_code"] == "ACTIVE_RISK_FLAG"

    def test_expired_record_is_record_expired(
            self, client, facilitator, fresh_snapshot, kya_stores):
        resp = _paid_post(client, _verdict_body(
            authorization_record=_expired_auth_payload()))
        body = resp.get_json()
        assert body["verdict"] == "hold"
        assert body["checks"]["authorization_record"] == "expired"
        assert body["reason_code"] == "RECORD_EXPIRED"

    def test_valid_record_is_record_unverifiable_registry_off(
            self, client, facilitator, fresh_snapshot, kya_stores,
            monkeypatch):
        # RECORD_UNVERIFIABLE is the degraded-mode code: it applies
        # when the registry cannot answer (here: disabled). With the
        # registry configured the same record verifies outright.
        monkeypatch.setenv("SEAL_REGISTRY_PATH", "off")
        resp = _paid_post(client, _verdict_body(
            authorization_record=_auth_payload()))
        body = resp.get_json()
        assert body["verdict"] == "hold"
        assert body["reason_code"] == "RECORD_UNVERIFIABLE"

    def test_clean_allow_has_null_reason_code(
            self, client, facilitator, fresh_snapshot, kya_stores):
        resp = _paid_post(client, _verdict_body())
        body = resp.get_json()
        assert body["verdict"] == "allow"
        assert body["reason_code"] is None

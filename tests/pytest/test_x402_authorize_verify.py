"""x402 authorization-record verification — paid endpoint tests.

Covers POST /api/x402/authorize/verify ($0.02) served by
``sincor2.x402_authorize_verify`` behind the standard facilitator
flow in ``sincor2.x402_trust_api``:

- unpaid -> 402, facilitator untouched;
- paid + REAL signed record (built with fee_authorization's own
  demo_record + sign_record and the fee-auth test helpers' synthetic
  approvers) -> 200, valid, signature "valid", settle called once;
- paid + tampered record -> 200 charged answer, valid false,
  signature "invalid";
- paid + expired record -> 200, valid false, expiry "expired";
- paid + scope expectation mismatch -> 200, scope "mismatch";
- malformed record WITH payment header -> 400, facilitator never
  called (and the payment is not consumed);
- replayed payment header -> 409 on second call, one settle total;
- discovery lists authorization-verify at "0.02";
- store_status honesty: single-use / revocation are checked against
  the server-side SEAL registry (sincor2.onchain.seal_registry) when
  one is configured — an isolated tmp registry in these tests — and
  report the store's real answer; with the registry disabled
  (SEAL_REGISTRY_PATH=off) they must report exactly "not_checked".
"""
from __future__ import annotations

import base64
import json
import time

import pytest
from flask import Flask

from sincor2.onchain.fee_authorization import demo_record, sign_record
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
PRICE = 20000

CHAIN = 84532
TOKEN_IN = "0x4200000000000000000000000000000000000006"
TOKEN_OUT = "0x036CbD53842c5426634e7929541eC2318f3dCF7e"
TREASURY = "0x09E2891432827D8835d2E9b83B25e2a5ba9612Ac"
NOW = 1_800_000_000


class MockFacilitator:
    def __init__(self) -> None:
        self.verify_calls = 0
        self.settle_calls = 0

    def verify(self, payment_payload, payment_requirements):
        self.verify_calls += 1
        auth = (payment_payload.get("payload") or {}).get("authorization") or {}
        ok = (
            int(auth.get("value", 0))
            >= int(payment_requirements["maxAmountRequired"])
            and str(auth.get("to", "")).lower()
            == str(payment_requirements["payTo"]).lower()
        )
        return VerifyResult(
            is_valid=ok, payer=str(auth.get("from", "")),
            invalid_reason="" if ok else "invalid_amount_or_payto")

    def settle(self, payment_payload, payment_requirements):
        self.settle_calls += 1
        auth = (payment_payload.get("payload") or {}).get("authorization") or {}
        return SettleResult(
            success=True, transaction=MOCK_TX,
            payer=str(auth.get("from", "")))


def _payment_header(*, amount: int = PRICE, nonce: int = 1) -> str:
    auth = {
        "from": PAYER, "to": PAY_TO, "value": str(amount),
        "validAfter": "0", "validBefore": "9999999999",
        "nonce": "0x" + f"{nonce:064x}",
    }
    payload = {
        "x402Version": 1, "scheme": "exact", "network": "base",
        "payload": {"signature": "0x" + "ab" * 65, "authorization": auth},
        "accepted": {
            "scheme": "exact", "network": "base",
            "maxAmountRequired": str(amount), "asset": USDC_BASE,
            "payTo": PAY_TO, "maxTimeoutSeconds": 120,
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


def _record_payload(*, ttl_secs: int = 3600, nonce: str = "verify-1",
                    **record_kw):
    """A REAL record + signatures, serialized exactly as a client
    would send them: canonical_dict fields + signatures."""
    approvers = synthetic_approvers(3, seed=0xA07)
    params = dict(chain_id=CHAIN, token_in=TOKEN_IN, token_out=TOKEN_OUT,
                  treasury=TREASURY, approvers=approvers, quorum=2,
                  nonce=nonce, ttl_secs=ttl_secs, now=int(time.time()))
    params.update(record_kw)
    record = demo_record(**params)
    body = record.canonical_dict()
    body["signatures"] = [sign_record(record, a) for a in approvers[:2]]
    return {"record": body}


def _post(client, payload, header=None):
    kwargs = {"json": payload}
    if header is not None:
        kwargs["headers"] = {"X-PAYMENT": header}
    return client.post("/api/x402/authorize/verify", **kwargs)


@pytest.fixture(autouse=True)
def _seal_registry_env(tmp_path, monkeypatch):
    """Isolate the SEAL registry per test: the endpoint resolves its
    store from SEAL_REGISTRY_PATH, and no test may share state with
    another test — or with the operator's real registry file."""
    monkeypatch.setenv(
        "SEAL_REGISTRY_PATH", str(tmp_path / "seal-registry.json"))


class TestAuthorizeVerify:
    def test_unpaid_returns_402_facilitator_untouched(
            self, client, facilitator):
        resp = _post(client, _record_payload())
        assert resp.status_code == 402
        body = resp.get_json()
        assert body["x402Version"] == 2
        (accepts,) = body["accepts"]
        assert accepts["amount"] == "20000"
        assert accepts["payTo"] == PAY_TO
        assert facilitator.verify_calls == 0
        assert facilitator.settle_calls == 0

    def test_paid_valid_record(self, client, facilitator):
        resp = _post(client, _record_payload(),
                     header=_payment_header(nonce=1))
        assert resp.status_code == 200
        body = resp.get_json()
        assert body["ok"] is True
        assert body["resource"] == "authorization-verify"
        assert body["valid"] is True
        assert body["checks"]["signature"] == "valid"
        assert body["checks"]["expiry"] == "valid"
        assert body["checks"]["scope"] == "not_requested"
        assert body["settlement"]["transaction"] == MOCK_TX
        assert facilitator.verify_calls == 1
        assert facilitator.settle_calls == 1

    def test_paid_tampered_record_is_charged_answer(
            self, client, facilitator):
        payload = _record_payload()
        # Flip a signed field AFTER signing: signatures no longer
        # recover approvers over this record's hash.
        payload["record"]["treasury"] = "0x" + "ab" * 20
        resp = _post(client, payload, header=_payment_header(nonce=2))
        assert resp.status_code == 200
        body = resp.get_json()
        assert body["valid"] is False
        assert body["checks"]["signature"] == "invalid"
        assert facilitator.settle_calls == 1

    def test_paid_expired_record(self, client, facilitator):
        payload = _record_payload(ttl_secs=10, now=int(time.time()) - 7200)
        resp = _post(client, payload, header=_payment_header(nonce=3))
        assert resp.status_code == 200
        body = resp.get_json()
        assert body["valid"] is False
        assert body["checks"]["expiry"] == "expired"
        assert body["checks"]["signature"] == "valid"
        assert facilitator.settle_calls == 1

    def test_paid_not_yet_valid_record(self, client, facilitator):
        # Record whose window starts in the future: the expiry check
        # must report "not_yet_valid", not "expired" (coordinator
        # precision fix — the reason string always distinguished the
        # two; the label now does too).
        payload = _record_payload(now=int(time.time()) + 7200)
        resp = _post(client, payload, header=_payment_header(nonce=9))
        assert resp.status_code == 200
        body = resp.get_json()
        assert body["valid"] is False
        assert body["checks"]["expiry"] == "not_yet_valid"
        assert facilitator.settle_calls == 1

    def test_paid_scope_mismatch(self, client, facilitator):
        payload = _record_payload()
        payload["expected"] = {"payee": "0x" + "ee" * 20,
                               "amount": 10**18}
        resp = _post(client, payload, header=_payment_header(nonce=4))
        assert resp.status_code == 200
        body = resp.get_json()
        assert body["valid"] is False
        assert body["checks"]["scope"] == "mismatch"
        assert facilitator.settle_calls == 1

    def test_paid_scope_match(self, client, facilitator):
        payload = _record_payload()
        payload["expected"] = {"payee": TREASURY, "amount": 10**18,
                               "purpose": "sincor.fee-conversion.v1"}
        resp = _post(client, payload, header=_payment_header(nonce=5))
        assert resp.status_code == 200
        body = resp.get_json()
        assert body["checks"]["scope"] == "match"
        assert body["valid"] is True

    def test_malformed_record_with_payment_400_never_charged(
            self, client, facilitator):
        header = _payment_header(nonce=6)
        for bad in ({"record": {}},
                    {"record": {"capability": "x"}},
                    {"record": {**_record_payload()["record"],
                                "signatures": ["0xdeadbeef"]}},
                    {}):
            resp = _post(client, bad, header=header)
            assert resp.status_code == 400, bad
        assert facilitator.verify_calls == 0
        assert facilitator.settle_calls == 0
        # The 400s released the payment reservation: the same header
        # can still buy a real answer afterwards.
        ok = _post(client, _record_payload(), header=header)
        assert ok.status_code == 200
        assert facilitator.settle_calls == 1

    def test_replayed_payment_409_settles_once(self, client, facilitator):
        header = _payment_header(nonce=7)
        first = _post(client, _record_payload(), header=header)
        assert first.status_code == 200
        second = _post(client, _record_payload(), header=header)
        assert second.status_code == 409
        assert facilitator.settle_calls == 1

    def test_store_status_checked_against_registry(
            self, client, facilitator):
        resp = _post(client, _record_payload(),
                     header=_payment_header(nonce=8))
        assert resp.status_code == 200
        body = resp.get_json()
        # The server-side SEAL registry is configured (isolated tmp
        # file): the endpoint reports the store's REAL answer for a
        # fresh record — checked, unused, not revoked — and the
        # EIP-712 scheme that verified it.
        assert body["store_status"] == "checked"
        assert body["checks"]["single_use"] == "unused"
        assert body["checks"]["revocation"] == "not_revoked"
        assert "server-side SEAL registry" in body["store_reason"]
        assert body["signature_scheme"] == "eip712"
        assert body["valid"] is True

    def test_store_status_honesty_when_registry_disabled(
            self, client, facilitator, monkeypatch):
        # With the store explicitly disabled, the endpoint must fall
        # back to the honest degraded report — exactly "not_checked",
        # never a fabricated "unused"/"not_revoked" pass.
        monkeypatch.setenv("SEAL_REGISTRY_PATH", "off")
        resp = _post(client, _record_payload(),
                     header=_payment_header(nonce=9))
        assert resp.status_code == 200
        body = resp.get_json()
        assert body["store_status"] == "not_checked"
        assert body["checks"]["single_use"] == "not_checked"
        assert body["checks"]["revocation"] == "not_checked"
        assert "not checked" in body["store_reason"]


class TestDiscovery:
    def test_discovery_lists_authorization_verify(self, client):
        resp = client.get("/api/x402")
        assert resp.status_code == 200
        by_id = {r["id"]: r for r in resp.get_json()["resources"]}
        entry = by_id["authorization-verify"]
        assert entry["available"] is True
        assert entry["method"] == "POST"
        assert entry["path"] == "/api/x402/authorize/verify"
        assert entry["amount_atomic"] == "20000"
        assert entry["price_usdc"] == "0.02"
        assert entry["asset"] == USDC_BASE
        assert entry["payTo"] == PAY_TO
        assert "not_checked" in entry["backed_by"]

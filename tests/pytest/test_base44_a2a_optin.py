"""Base44 fix #1 (A2A extension) — the A2A surface requires the same
positive opt-in as ``sincor2.payment_verifier``.

Fix #1 converted ``payment_verifier.PaymentVerifier`` from a
FLASK_ENV-based dev bypass to the explicit ``PAYMENT_VERIFY_SIMULATED=1``
opt-in, but ``a2a_integration`` carries its OWN duplicate
``PaymentVerifier`` — the one the A2A money path actually calls — plus
two payment gates (message/send and message/stream), and all of them
still skipped verification whenever ``FLASK_ENV`` was a dev/test value.
This extension closes that gap with the identical pattern: every
bypass/skip keys on ``PAYMENT_VERIFY_SIMULATED=1`` (via
``sincor2.payment_verifier.simulated_verification_enabled``, the
canonical definition), simulated records stay honestly labeled
``dev_bypass``, and the opt-in armed in production is refused.

Note: ``a2a_bootstrap`` rebinds ``ai.PaymentVerifier`` to
``payment_verifier``'s class at app startup, so in a bootstrapped app
the A2A handlers call the (already fixed) resilient verifier — but the
two payment gates live in ``a2a_integration`` itself and skipped on
FLASK_ENV regardless of the binding, and any embedding that registers
``A2ARouter`` without the bootstrap used the duplicate class directly.
The verifier tests below therefore stub whichever class is bound.
"""

import time
import uuid

import pytest
from eth_account import Account
from eth_account.messages import encode_defunct

import sincor2.a2a_integration as ai
import sincor2.payment_verifier as pv
import sincor2.settlement_proofs as sp

TX = "0x" + "ab" * 32


def _real_path_rejects(monkeypatch):
    """Force the A2A-bound verifier down its real path, serving a failed
    receipt, with the simulated opt-in removed.

    ``ai.PaymentVerifier`` is rebound to ``payment_verifier``'s resilient
    class by ``a2a_bootstrap`` at app startup, so which class is bound
    depends on whether an app-bootstrapping test already ran in this
    process. Stub whichever class is bound: the duplicate reads
    ``BASE_RPC_URL`` directly; the bound class fetches receipts through
    ``_fetch_receipt`` with public fallbacks (mirrors fix #1's helper).
    """
    monkeypatch.delenv("PAYMENT_VERIFY_SIMULATED", raising=False)
    if ai.PaymentVerifier is pv.PaymentVerifier:
        monkeypatch.setenv("BASE_RPC_URL", "https://127.0.0.1:1/")
        monkeypatch.setattr(pv.PaymentVerifier, "_PUBLIC_FALLBACKS", ())
        monkeypatch.setattr(pv.PaymentVerifier, "_BACKOFF_BASE", 0)
        monkeypatch.setattr(
            pv.PaymentVerifier, "_fetch_receipt",
            classmethod(lambda cls, url, tx: {"status": "0x0", "logs": []}),
        )
    else:
        monkeypatch.delenv("BASE_RPC_URL", raising=False)


def _signed_params(caller_id: str, skill_id: str, text: str) -> dict:
    """Fresh EIP-191 create-auth params from an unregistered wallet."""
    acct = Account.create()
    ts = int(time.time())
    nonce = uuid.uuid4().hex
    message = ai._auth_create_message(caller_id, skill_id, ts, nonce)
    sig = "0x" + acct.sign_message(encode_defunct(text=message)).signature.hex()
    return {
        "skillId": skill_id,
        "callerId": caller_id,
        "ownerWallet": acct.address,
        "authSignature": sig,
        "authTimestamp": ts,
        "authNonce": nonce,
        "message": {"parts": [{"text": text}]},
    }


def _send(client, skill_id: str, text: str, caller_id: str):
    return client.post(
        "/api/a2a",
        json={"jsonrpc": "2.0", "id": 1, "method": "message/send",
              "params": _signed_params(caller_id, skill_id, text)},
    )


def _stream_payloads(client, skill_id: str, text: str, caller_id: str):
    import json

    resp = client.post(
        "/api/a2a",
        json={"jsonrpc": "2.0", "id": 2, "method": "message/stream",
              "params": _signed_params(caller_id, skill_id, text)},
    )
    assert resp.status_code == 200
    events = []
    for line in resp.get_data(as_text=True).splitlines():
        if line.startswith("data: "):
            events.append(json.loads(line[6:]))
    return events


class TestA2AVerifierOptIn:
    def test_dev_env_alone_no_longer_bypasses_is_verified(self, monkeypatch):
        # FLASK_ENV=test is set by the harness; remove the opt-in so the
        # real path runs and rejects the failed receipt — no bypass True.
        _real_path_rejects(monkeypatch)
        assert ai.PaymentVerifier.is_verified("0x" + "a1" * 32, 10**18) is False

    def test_dev_env_alone_no_longer_bypasses_verified_tx_data(self, monkeypatch):
        _real_path_rejects(monkeypatch)
        assert ai.PaymentVerifier.verified_tx_data("0x" + "a2" * 32, 10**18) is None

    def test_dev_env_alone_verified_amount_wei_uses_real_path(self, monkeypatch):
        # The real path fails closed (PaymentRpcError: no RPC configured)
        # instead of quietly returning None via the old FLASK_ENV bypass.
        monkeypatch.delenv("PAYMENT_VERIFY_SIMULATED", raising=False)
        monkeypatch.delenv("BASE_RPC_URL", raising=False)
        if ai.PaymentVerifier is pv.PaymentVerifier:
            monkeypatch.setattr(pv.PaymentVerifier, "_PUBLIC_FALLBACKS", ())
            monkeypatch.setattr(pv.PaymentVerifier, "_BACKOFF_BASE", 0)
            monkeypatch.setattr(
                pv.PaymentVerifier, "_fetch_receipt",
                classmethod(lambda cls, url, tx: (_ for _ in ()).throw(
                    RuntimeError("connection refused"))),
            )
        with pytest.raises(ai.PaymentVerifier.PaymentRpcError):
            ai.PaymentVerifier.verified_amount_wei("0x" + "a3" * 32)

    def test_opt_in_simulates_is_verified(self, monkeypatch):
        monkeypatch.setenv("PAYMENT_VERIFY_SIMULATED", "1")
        assert ai.PaymentVerifier.is_verified("0x" + "a4" * 32, 10**18) is True

    def test_opt_in_simulates_verified_tx_data_labeled(self, monkeypatch):
        monkeypatch.setenv("PAYMENT_VERIFY_SIMULATED", "1")
        rec = ai.PaymentVerifier.verified_tx_data("0x" + "a5" * 32, 10**18)
        assert rec is not None
        assert rec["verification"] == "dev_bypass"
        assert rec["verified_transfer"] is False

    def test_opt_in_verified_amount_wei_returns_none(self, monkeypatch):
        monkeypatch.setenv("PAYMENT_VERIFY_SIMULATED", "1")
        assert ai.PaymentVerifier.verified_amount_wei("0x" + "a6" * 32) is None


class TestPaymentGateOptIn:
    """The message/send payment gate must not skip on FLASK_ENV alone."""

    def test_gate_blocks_unpaid_send_without_opt_in(self, client, monkeypatch):
        monkeypatch.delenv("PAYMENT_VERIFY_SIMULATED", raising=False)
        resp = _send(client, "compliance-sbom", "Run compliance scan",
                     "b44-a2a-gate-blocked")
        assert resp.status_code == 200  # JSON-RPC envelope convention
        body = resp.get_json()
        assert body["error"]["code"] == -32000
        assert "Payment required" in body["error"]["message"]

    def test_gate_skips_unpaid_send_with_opt_in(self, client, monkeypatch):
        monkeypatch.setenv("PAYMENT_VERIFY_SIMULATED", "1")
        resp = _send(client, "compliance-sbom", "Run compliance scan",
                     "b44-a2a-gate-open")
        assert resp.status_code == 200
        body = resp.get_json()
        assert body.get("error", {}).get("code") != -32000


class TestStreamGateOptIn:
    """The message/stream payment gate must not skip on FLASK_ENV alone."""

    def test_stream_gate_blocks_unpaid_without_opt_in(self, client, monkeypatch):
        monkeypatch.delenv("PAYMENT_VERIFY_SIMULATED", raising=False)
        events = _stream_payloads(client, "quality-audit", "Audit this",
                                  "b44-a2a-stream-blocked")
        assert events
        assert events[0]["error"]["code"] == -32000

    def test_stream_gate_skips_unpaid_with_opt_in(self, client, monkeypatch):
        monkeypatch.setenv("PAYMENT_VERIFY_SIMULATED", "1")
        events = _stream_payloads(client, "quality-audit", "Audit this",
                                  "b44-a2a-stream-open")
        assert events
        assert all(e.get("error", {}).get("code") != -32000 for e in events)


class TestDevBypassActive:
    def test_follows_opt_in_not_flask_env(self, monkeypatch):
        monkeypatch.setenv("FLASK_ENV", "test")
        monkeypatch.delenv("PAYMENT_VERIFY_SIMULATED", raising=False)
        assert sp.dev_bypass_active() is False
        monkeypatch.setenv("PAYMENT_VERIFY_SIMULATED", "1")
        assert sp.dev_bypass_active() is True

    def test_dev_flask_env_alone_is_not_bypass(self, monkeypatch):
        monkeypatch.setenv("FLASK_ENV", "development")
        monkeypatch.delenv("PAYMENT_VERIFY_SIMULATED", raising=False)
        assert sp.dev_bypass_active() is False


class TestProductionRefusal:
    def test_simulated_mode_refuses_in_production(self, monkeypatch):
        monkeypatch.setenv("FLASK_ENV", "production")
        monkeypatch.setenv("PAYMENT_VERIFY_SIMULATED", "1")
        with pytest.raises(RuntimeError, match="PAYMENT_VERIFY_SIMULATED"):
            ai._simulated_verification_mode()

    def test_is_verified_refuses_simulated_in_production(self, monkeypatch):
        monkeypatch.setenv("FLASK_ENV", "production")
        monkeypatch.setenv("PAYMENT_VERIFY_SIMULATED", "1")
        with pytest.raises(RuntimeError, match="PAYMENT_VERIFY_SIMULATED"):
            ai.PaymentVerifier.is_verified(TX, 10**18)

    def test_simulated_mode_ok_in_production_without_opt_in(self, monkeypatch):
        monkeypatch.setenv("FLASK_ENV", "production")
        monkeypatch.delenv("PAYMENT_VERIFY_SIMULATED", raising=False)
        assert ai._simulated_verification_mode() is False

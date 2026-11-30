"""Base44 fix #1 — payment verification requires a positive opt-in.

Before the fix, ``PaymentVerifier`` skipped the on-chain check whenever
``FLASK_ENV`` was a dev/test value: a leftover ``FLASK_ENV=development``
in production would accept every tx_hash as paid. Now simulated
verification happens ONLY when ``PAYMENT_VERIFY_SIMULATED=1`` is set
explicitly, and that combination in production is a fatal
misconfiguration (boot-time assertion + per-call refusal).
"""

import pytest

import sincor2.payment_verifier as pv
from sincor2.payment_verifier import PaymentVerifier

TX = "0x" + "ab" * 32


def _no_rpc(monkeypatch):
    """Fail the test if any RPC fetch is attempted."""
    def _boom(cls, url, tx):
        raise AssertionError("RPC fetch attempted during simulated verification")
    monkeypatch.setattr(PaymentVerifier, "_fetch_receipt", classmethod(_boom))


def _failed_receipt(monkeypatch):
    """Serve a real (failed-status) receipt through the chain path."""
    monkeypatch.setenv("BASE_RPC_URL", "https://127.0.0.1:1/")
    monkeypatch.setattr(PaymentVerifier, "_PUBLIC_FALLBACKS", ())
    monkeypatch.setattr(PaymentVerifier, "_BACKOFF_BASE", 0)
    monkeypatch.setattr(
        PaymentVerifier, "_fetch_receipt",
        classmethod(lambda cls, url, tx: {"status": "0x0", "logs": []}),
    )


class TestPositiveOptIn:
    def test_dev_env_alone_no_longer_bypasses_is_verified(self, monkeypatch):
        # FLASK_ENV=test is set by the harness; remove the opt-in.
        monkeypatch.delenv("PAYMENT_VERIFY_SIMULATED", raising=False)
        _failed_receipt(monkeypatch)
        # Real path runs and rejects the failed receipt — no bypass True.
        assert PaymentVerifier.is_verified(TX, 10**18) is False

    def test_dev_env_alone_no_longer_bypasses_verified_tx_data(self, monkeypatch):
        monkeypatch.delenv("PAYMENT_VERIFY_SIMULATED", raising=False)
        _failed_receipt(monkeypatch)
        assert PaymentVerifier.verified_tx_data(TX, 10**18) is None

    def test_opt_in_simulates_is_verified_without_rpc(self, monkeypatch):
        monkeypatch.setenv("PAYMENT_VERIFY_SIMULATED", "1")
        _no_rpc(monkeypatch)
        assert PaymentVerifier.is_verified(TX, 10**18) is True

    def test_opt_in_simulates_verified_tx_data_without_rpc(self, monkeypatch):
        monkeypatch.setenv("PAYMENT_VERIFY_SIMULATED", "1")
        _no_rpc(monkeypatch)
        rec = PaymentVerifier.verified_tx_data(TX, 10**18)
        assert rec is not None
        assert rec["verification"] == "dev_bypass"
        assert rec["verified_transfer"] is False

    def test_opt_in_verified_amount_wei_returns_none(self, monkeypatch):
        monkeypatch.setenv("PAYMENT_VERIFY_SIMULATED", "1")
        _no_rpc(monkeypatch)
        assert PaymentVerifier.verified_amount_wei(TX) is None

    def test_opt_in_must_be_exactly_1(self, monkeypatch):
        monkeypatch.setenv("PAYMENT_VERIFY_SIMULATED", "true")
        assert pv.simulated_verification_enabled() is False
        monkeypatch.setenv("PAYMENT_VERIFY_SIMULATED", "1")
        assert pv.simulated_verification_enabled() is True


class TestProductionRefusal:
    def test_boot_assertion_raises_in_production(self, monkeypatch):
        monkeypatch.setenv("FLASK_ENV", "production")
        monkeypatch.setenv("PAYMENT_VERIFY_SIMULATED", "1")
        with pytest.raises(RuntimeError, match="PAYMENT_VERIFY_SIMULATED"):
            pv.assert_payment_verifier_config()

    def test_boot_assertion_ok_in_test_env(self, monkeypatch):
        monkeypatch.setenv("FLASK_ENV", "test")
        monkeypatch.setenv("PAYMENT_VERIFY_SIMULATED", "1")
        pv.assert_payment_verifier_config()  # must not raise

    def test_boot_assertion_ok_in_production_without_opt_in(self, monkeypatch):
        monkeypatch.setenv("FLASK_ENV", "production")
        monkeypatch.delenv("PAYMENT_VERIFY_SIMULATED", raising=False)
        pv.assert_payment_verifier_config()  # must not raise

    def test_is_verified_refuses_simulated_in_production(self, monkeypatch):
        monkeypatch.setenv("FLASK_ENV", "production")
        monkeypatch.setenv("PAYMENT_VERIFY_SIMULATED", "1")
        with pytest.raises(RuntimeError, match="PAYMENT_VERIFY_SIMULATED"):
            PaymentVerifier.is_verified(TX, 10**18)

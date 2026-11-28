"""Tests for the outbound sincor-x402 machine-spend middleware.

Everything is mocked: no network, no real facilitator, no real payment.
The live facilitator credential is not wired in production yet; the
middleware's live path stays behind a default-off env flag.
"""

import json
import time

import pytest

from sincor2.x402_buyer import (
    MalformedChallenge,
    UnsupportedPayment,
    X402Buyer,
    USDC_BASE_ADDRESS,
)
from sincor2.x402_spend import (
    PLATFORM_FEE_BPS,
    CarryInputs,
    DailyCapExceeded,
    LiveSpendDisabled,
    PerTxCapExceeded,
    SettlementNotVerified,
    SpendRefused,
    SpentProofStore,
    SpendingEnvelope,
    X402SpendMiddleware,
    evaluate_carry,
    platform_fee_usd,
)

WALLET = "0x1111111111111111111111111111111111111111"
PAY_TO = "0x2222222222222222222222222222222222222222"
TX_HASH = "0x" + "cd" * 32
URL = "https://seller.example/paid-thing"


def carry(**kw):
    base = dict(
        expected_value_usd=10.0,
        p_success=0.9,
        inference_cost_usd=0.01,
        base_gas_usd=0.001,
    )
    base.update(kw)
    return CarryInputs(**base)


# ---------------------------------------------------------------------------
# Carry gate math
# ---------------------------------------------------------------------------


def test_fee_is_500_bps_of_payment():
    assert PLATFORM_FEE_BPS == 500
    assert platform_fee_usd(0.02) == pytest.approx(0.001)
    assert platform_fee_usd(1.0) == pytest.approx(0.05)


def test_carry_positive_clears():
    d = evaluate_carry(0.02, carry())
    assert d.clears is True
    assert d.gross_expected_usd == pytest.approx(9.0)
    assert d.fee_usd == pytest.approx(0.001)
    assert d.total_cost_usd == pytest.approx(0.012)


def test_carry_negative_blocks():
    d = evaluate_carry(0.02, carry(expected_value_usd=0.01, p_success=0.5))
    assert d.clears is False
    assert d.margin_usd < 0


def test_carry_edge_equality_does_not_clear():
    # EV*p exactly equals inference + gas + fee -> strict > fails.
    # amount 1.00 -> fee 0.05; costs 0.10 + 0.05 = 0.15; EV*p = 0.15.
    d = evaluate_carry(
        1.0,
        carry(
            expected_value_usd=0.30,
            p_success=0.5,
            inference_cost_usd=0.10,
            base_gas_usd=0.0,
        ),
    )
    assert d.gross_expected_usd == pytest.approx(0.15)
    assert d.total_cost_usd == pytest.approx(0.15)
    assert d.clears is False


def test_carry_rejects_bad_probability():
    with pytest.raises(ValueError):
        evaluate_carry(0.02, carry(p_success=1.5))
    with pytest.raises(ValueError):
        evaluate_carry(0.02, carry(p_success=-0.1))


# ---------------------------------------------------------------------------
# Spending envelope caps
# ---------------------------------------------------------------------------


def test_per_tx_cap_enforced():
    env = SpendingEnvelope(per_tx_cap_usd=0.05, daily_cap_usd=10.0)
    env.check(0.05, spent_today_usd=0.0)
    with pytest.raises(PerTxCapExceeded):
        env.check(0.050001, spent_today_usd=0.0)


def test_daily_cap_enforced():
    env = SpendingEnvelope(per_tx_cap_usd=1.0, daily_cap_usd=0.10)
    env.check(0.04, spent_today_usd=0.06)
    with pytest.raises(DailyCapExceeded):
        env.check(0.05, spent_today_usd=0.06)


# ---------------------------------------------------------------------------
# Middleware fixtures
# ---------------------------------------------------------------------------


def challenge_body(amount_atomic=20000, **overrides):
    body = {
        "accepts": [
            {
                "amount": str(amount_atomic),
                "asset": USDC_BASE_ADDRESS,
                "network": "eip155:8453",
                "payTo": PAY_TO,
                "validBefore": int(time.time()) + 600,
            }
        ]
    }
    body["accepts"][0].update(overrides)
    return body


class FakeTransport:
    """Unpaid leg -> 402 challenge; paid leg (X-PAYMENT header) -> 200."""

    def __init__(self, body=None, paid_status=200):
        self.body = body if body is not None else challenge_body()
        self.paid_status = paid_status
        self.calls = []

    def __call__(self, url, method, body, headers):
        self.calls.append((url, method, dict(headers or {})))
        if headers and ("X-PAYMENT" in headers or "PAYMENT-SIGNATURE" in headers):
            return self.paid_status, {}, json.dumps({"result": "data"}).encode()
        return 402, {}, json.dumps(self.body).encode()


class MockFacilitator:
    def __init__(self, result=None):
        self.result = result or {
            "success": True,
            "transaction": TX_HASH,
            "status": "settled",
        }
        self.calls = []

    def settle(self, payment_payload, requirements):
        self.calls.append((payment_payload, requirements))
        return dict(self.result)


def make_middleware(tmp_path, *, transport=None, facilitator=None,
                    verifier=None, live=True, envelope=None, signer=None):
    signed = []

    def fake_signer(typed_data):
        signed.append(typed_data)
        return "0x" + "ab" * 65

    buyer = X402Buyer(WALLET, signer or fake_signer, max_payment_usd=5.0)
    store = SpentProofStore(tmp_path / "spent_proofs.json")
    mw = X402SpendMiddleware(
        buyer,
        facilitator=facilitator or MockFacilitator(),
        proof_store=store,
        envelope=envelope or SpendingEnvelope(1.0, 10.0),
        settlement_verifier=verifier or (lambda tx, req: True),
        transport=transport or FakeTransport(),
        live_enabled=live,
    )
    return mw, signed, store


# ---------------------------------------------------------------------------
# Middleware behaviour
# ---------------------------------------------------------------------------


def test_happy_path_mock_facilitator(tmp_path):
    mw, signed, store = make_middleware(tmp_path)
    out = mw.fetch_paid(URL, carry=carry())
    assert out["paid"] is True
    assert out["data"] == {"result": "data"}
    assert out["tx_hash"] == TX_HASH
    assert len(signed) == 1
    proofs = store.all()
    assert len(proofs) == 1
    p = proofs[0]
    assert p["status"] == "settled_verified"
    assert p["tx_hash"] == TX_HASH
    assert p["amount_usd"] == pytest.approx(0.02)
    assert store.spent_today_usd() == pytest.approx(0.02)


def test_gate_failure_no_signature_no_facilitator(tmp_path):
    fac = MockFacilitator()
    mw, signed, store = make_middleware(tmp_path, facilitator=fac)
    with pytest.raises(SpendRefused):
        mw.fetch_paid(URL, carry=carry(expected_value_usd=0.001, p_success=0.1))
    assert signed == []
    assert fac.calls == []
    assert store.all() == []


def test_per_tx_cap_breach_no_signature(tmp_path):
    mw, signed, _ = make_middleware(
        tmp_path, envelope=SpendingEnvelope(0.01, 10.0))
    with pytest.raises(PerTxCapExceeded):
        mw.fetch_paid(URL, carry=carry())
    assert signed == []


def test_daily_cap_breach_no_signature(tmp_path):
    mw, signed, store = make_middleware(
        tmp_path, envelope=SpendingEnvelope(1.0, 0.03))
    mw.fetch_paid(URL, carry=carry())  # spends 0.02
    with pytest.raises(DailyCapExceeded):
        mw.fetch_paid(URL, carry=carry())  # another 0.02 would exceed 0.03
    assert len(signed) == 1


def test_malformed_challenge_rejected(tmp_path):
    transport = FakeTransport(body={"accepts": [{"amount": "20000"}]})
    mw, signed, _ = make_middleware(tmp_path, transport=transport)
    with pytest.raises(MalformedChallenge):
        mw.fetch_paid(URL, carry=carry())
    assert signed == []


def test_unsupported_network_rejected(tmp_path):
    transport = FakeTransport(body=challenge_body(network="eip155:1"))
    mw, signed, _ = make_middleware(tmp_path, transport=transport)
    with pytest.raises(UnsupportedPayment):
        mw.fetch_paid(URL, carry=carry())
    assert signed == []


def test_live_disabled_by_default_blocks_before_signing(tmp_path):
    mw, signed, _ = make_middleware(tmp_path, live=False)
    with pytest.raises(LiveSpendDisabled):
        mw.fetch_paid(URL, carry=carry())
    assert signed == []


def test_pending_settlement_is_not_paid(tmp_path):
    fac = MockFacilitator(
        result={"success": False, "status": "pending", "transaction": TX_HASH})
    transport = FakeTransport()
    mw, signed, store = make_middleware(
        tmp_path, facilitator=fac, transport=transport)
    with pytest.raises(SettlementNotVerified):
        mw.fetch_paid(URL, carry=carry())
    # Resource was never re-requested with a payment header.
    assert all("X-PAYMENT" not in c[2] for c in transport.calls)
    assert store.spent_today_usd() == 0.0


def test_unverified_settlement_not_treated_as_paid(tmp_path):
    transport = FakeTransport()
    mw, signed, store = make_middleware(
        tmp_path, transport=transport, verifier=lambda tx, req: False)
    with pytest.raises(SettlementNotVerified):
        mw.fetch_paid(URL, carry=carry())
    assert all("X-PAYMENT" not in c[2] for c in transport.calls)
    proofs = store.all()
    assert len(proofs) == 1
    assert proofs[0]["status"] == "settlement_unverified"
    assert store.spent_today_usd() == 0.0


def test_spent_proof_is_durable_across_instances(tmp_path):
    mw, _, _ = make_middleware(tmp_path)
    mw.fetch_paid(URL, carry=carry())
    store2 = SpentProofStore(tmp_path / "spent_proofs.json")
    assert len(store2.all()) == 1
    assert store2.spent_today_usd() == pytest.approx(0.02)


def test_http_facilitator_verify_then_settle():
    from sincor2.x402_spend import HttpFacilitatorClient

    calls = []

    def post(url, body):
        calls.append(url)
        if url.endswith("/verify"):
            return {"isValid": True, "payer": WALLET}
        return {"success": True, "transaction": TX_HASH, "status": "settled"}

    client = HttpFacilitatorClient("https://facilitator.example", post_fn=post)
    req = X402Buyer.parse_402(challenge_body())
    out = client.settle({"x402Version": 2}, req)
    assert out["success"] is True
    assert calls == [
        "https://facilitator.example/verify",
        "https://facilitator.example/settle",
    ]


def test_http_facilitator_verify_rejection_never_settles():
    from sincor2.x402_spend import HttpFacilitatorClient, SettlementNotVerified

    calls = []

    def post(url, body):
        calls.append(url)
        return {"isValid": False, "invalidReason": "invalid_signature"}

    client = HttpFacilitatorClient("https://facilitator.example", post_fn=post)
    req = X402Buyer.parse_402(challenge_body())
    with pytest.raises(SettlementNotVerified):
        client.settle({"x402Version": 2}, req)
    assert calls == ["https://facilitator.example/verify"]


def test_unpaid_200_passes_through(tmp_path):
    class FreeTransport:
        def __call__(self, url, method, body, headers):
            return 200, {}, json.dumps({"free": True}).encode()

    mw, signed, _ = make_middleware(tmp_path, transport=FreeTransport())
    out = mw.fetch_paid(URL, carry=carry())
    assert out == {"ok": True, "paid": False, "data": {"free": True}}
    assert signed == []

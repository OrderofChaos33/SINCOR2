"""Tests for the outbound sincor-x402 machine-spend middleware.

Everything is mocked: no network, no real facilitator, no real payment.
The live facilitator credential is not wired in production yet; the
middleware's live path stays behind a default-off env flag.
"""

import json
import threading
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
    SpendError,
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
    # W-228: the facilitator DID settle — the money moved — so the
    # payment counts toward the daily cap as spent-but-unreconciled,
    # even though it is never treated as paid (asserted above).
    assert proofs[0]["settle_success"] is True
    assert store.spent_today_usd() == pytest.approx(0.02)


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


# ---------------------------------------------------------------------------
# Hunt 77 fixes — W-228 (settled-but-uncounted + retry re-pay),
# W-229 (daily-cap check-then-act race), dev-watch hedge 540.
# PoC: red-team-scratch/poc77_x402_spend_cap_and_repay.py
# ---------------------------------------------------------------------------


def test_live_middleware_requires_settlement_verifier(tmp_path):
    # W-228: settlement_verifier=None was the constructor default — a
    # live middleware built that way settles payments it can NEVER
    # verify and records them unverified (fail-open). Construction must
    # refuse it; with live spend off, no verifier is needed.
    buyer = X402Buyer(WALLET, lambda td: "0x" + "ab" * 65,
                      max_payment_usd=5.0)
    with pytest.raises(ValueError):
        X402SpendMiddleware(
            buyer, facilitator=MockFacilitator(),
            proof_store=SpentProofStore(tmp_path / "p.json"),
            settlement_verifier=None, live_enabled=True)
    X402SpendMiddleware(
        buyer, facilitator=MockFacilitator(),
        proof_store=SpentProofStore(tmp_path / "p2.json"),
        settlement_verifier=None, live_enabled=False)


def test_settled_but_unverified_counts_toward_daily_cap(tmp_path):
    # W-228 (PoC scenario A, with a verifier wired): the facilitator
    # settles (money moved) but the verifier does not confirm. The
    # payment is not treated as paid — but it MUST count toward the
    # daily cap, so retrying the same purchase hits the cap instead of
    # settling a second authorization.
    fac = MockFacilitator()
    mw, signed, store = make_middleware(
        tmp_path, facilitator=fac, verifier=lambda tx, req: False,
        envelope=SpendingEnvelope(1.0, 0.03))
    with pytest.raises(SettlementNotVerified):
        mw.fetch_paid(URL, carry=carry())
    assert store.spent_today_usd() == pytest.approx(0.02)
    with pytest.raises(DailyCapExceeded):
        mw.fetch_paid(URL, carry=carry())
    assert len(fac.calls) == 1  # settled exactly once
    assert len(signed) == 1


def test_retry_reuses_inflight_authorization(tmp_path):
    # W-228: after a VERIFIED settlement whose paid re-request fails
    # (ambiguous outcome — reconcile, do not re-pay), a caller retry of
    # the same logical purchase reuses the W-75 journaled authorization:
    # no fresh signature, no fresh nonce, same payment_id. The seller's
    # challenge carries no nonce, so each parse mints a random one —
    # without the journal the retry would sign (and settle) a second,
    # distinct authorization.
    transport = FakeTransport(paid_status=500)
    fac = MockFacilitator()
    mw, signed, store = make_middleware(
        tmp_path, transport=transport, facilitator=fac)
    with pytest.raises(SpendError):
        mw.fetch_paid(URL, carry=carry())
    transport.paid_status = 200
    out = mw.fetch_paid(URL, carry=carry())
    assert out["paid"] is True
    assert len(signed) == 1  # signed exactly once across both attempts
    nonces = [c[0]["payload"]["authorization"]["nonce"] for c in fac.calls]
    assert len(fac.calls) == 2 and nonces[0] == nonces[1]
    assert out["payment_id"] == store.all()[0]["payment_id"]


def test_concurrent_fetch_cannot_breach_daily_cap(tmp_path):
    # W-229 (PoC scenario B): daily cap $0.03, two concurrent $0.02
    # payments. envelope.check() alone is check-then-act — both calls
    # pass while spent == 0. The atomic reservation taken before
    # signing must let exactly one payment proceed.
    barrier = threading.Barrier(2)

    class BarrierFacilitator(MockFacilitator):
        def settle(self, payment_payload, requirements):
            try:
                barrier.wait(timeout=2)
            except threading.BrokenBarrierError:
                pass
            return super().settle(payment_payload, requirements)

    fac = BarrierFacilitator()
    mw, signed, store = make_middleware(
        tmp_path, facilitator=fac, envelope=SpendingEnvelope(1.0, 0.03))
    results, errors = [], []

    def run():
        try:
            results.append(mw.fetch_paid(URL, carry=carry()))
        except Exception as exc:  # collected for assertion below
            errors.append(exc)

    threads = [threading.Thread(target=run) for _ in range(2)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=30)
    assert len(results) == 1
    assert len(errors) == 1 and isinstance(errors[0], DailyCapExceeded)
    assert len(fac.calls) == 1
    assert store.spent_today_usd() == pytest.approx(0.02)


def test_settle_exception_becomes_unreconciled_w230(tmp_path):
    # Hunt 78, W-230 SUPERSEDES the W-229-era expectation that a
    # raising settle releases the reservation: a generic settle
    # exception is client-side indistinguishable from "settled
    # onchain, response lost", so releasing would free cap for money
    # that may have moved and let a retry pay twice. The reservation
    # now converts to an UNRECONCILED proof that counts toward the
    # cap and blocks re-payment until reconciled. (Release survives
    # only for provably pre-broadcast failures — see
    # test_x402_spend_w230_w231.py.)
    class BoomFacilitator(MockFacilitator):
        def settle(self, payment_payload, requirements):
            raise RuntimeError("facilitator unreachable")

    mw, signed, store = make_middleware(
        tmp_path, facilitator=BoomFacilitator(),
        envelope=SpendingEnvelope(1.0, 0.03))
    with pytest.raises(RuntimeError):
        mw.fetch_paid(URL, carry=carry())
    records = store.all()
    assert len(records) == 1
    assert records[0]["status"] == "settlement_unreconciled"
    assert store.spent_today_usd() == pytest.approx(0.02)
    # A later healthy attempt cannot silently re-pay the same logical
    # payment while the first is unreconciled: settle is never called.
    mw._facilitator = MockFacilitator()
    with pytest.raises((DailyCapExceeded, SettlementNotVerified)):
        mw.fetch_paid(URL, carry=carry())
    assert mw._facilitator.calls == []
    # After the operator reconciles the nonce as definitively
    # unsettled, the purchase un-wedges and pays — exactly once.
    mw.reconcile_unreconciled(records[0]["nonce"], settled=False)
    out = mw.fetch_paid(URL, carry=carry())
    assert out["paid"] is True
    assert len(mw._facilitator.calls) == 1
    assert store.spent_today_usd() == pytest.approx(0.02)


def test_nonjson_402_body_never_produces_signature(tmp_path):
    # Hedge 540 regression: the 402 body is parsed exactly once and an
    # unparsable challenge is a refusal BEFORE signing — never a pass.
    class GarbageTransport:
        def __call__(self, url, method, body, headers):
            return 402, {}, b"<html>not a payment challenge</html>"

    mw, signed, _ = make_middleware(tmp_path, transport=GarbageTransport())
    with pytest.raises(MalformedChallenge):
        mw.fetch_paid(URL, carry=carry())
    assert signed == []


def test_unpaid_200_passes_through(tmp_path):
    class FreeTransport:
        def __call__(self, url, method, body, headers):
            return 200, {}, json.dumps({"free": True}).encode()

    mw, signed, _ = make_middleware(tmp_path, transport=FreeTransport())
    out = mw.fetch_paid(URL, carry=carry())
    assert out == {"ok": True, "paid": False, "data": {"free": True}}
    assert signed == []

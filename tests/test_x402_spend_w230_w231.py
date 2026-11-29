"""Hunt 78 regression tests — W-230 and W-231 on the W-229 machinery.

PoCs: red-team-scratch/poc78_spend_fixes_and_settle_ambiguity.py
(scenarios C and D).

W-230: a facilitator settle that SETTLES onchain and then RAISES
(response lost after broadcast) is client-side indistinguishable from
a pre-broadcast failure. The W-229 code released the reservation and
recorded nothing: the settled payment counted $0 toward the daily cap
and a retry wedged on the spent nonce until validBefore expiry, then
paid a SECOND time. Fix: an ambiguous settle exception converts the
reservation into an UNRECONCILED proof that counts toward the cap and
blocks re-payment of the same nonce until an operator reconciles it
against chain state. Only a provably pre-broadcast rejection (the
HTTP facilitator's verify phase — /verify moves nothing) releases.

W-231: an abandoned reservation (process killed mid-payment) had no
expiry and encumbered the daily cap until UTC rollover. Fix:
reservations carry an expiry (the authorization's validBefore where
known, else a bounded TTL) and are reaped lazily: past validBefore the
authorization can never settle, so the record is dropped (provably
unsettled); expired with validity unknown it ages into the same
unreconciled state as W-230 rather than vanishing silently.
"""

import json
import time
from datetime import datetime, timezone

import pytest

from sincor2.x402_buyer import USDC_BASE_ADDRESS, X402Buyer
from sincor2.x402_spend import (
    RESERVATION_TTL_SECONDS,
    CarryInputs,
    DailyCapExceeded,
    HttpFacilitatorClient,
    SettlementNotVerified,
    SettlementRejected,
    SpentProofStore,
    SpendingEnvelope,
    X402SpendMiddleware,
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


class SettleThenRaise:
    """PoC 78 scenario C: the facilitator ledger settles the nonce
    (money moved), then the response is lost — raises AFTER settle."""

    def __init__(self):
        self.spent_nonces = set()
        self.settle_attempts = 0
        self.last_nonce = None

    def settle(self, payment_payload, requirements):
        self.settle_attempts += 1
        nonce = payment_payload["payload"]["authorization"]["nonce"]
        self.last_nonce = nonce
        if nonce in self.spent_nonces:
            return {"success": False, "transaction": "", "status": "nonce_used"}
        self.spent_nonces.add(nonce)  # money moved
        raise ConnectionError("response lost after broadcast")


def make_middleware(tmp_path, *, transport=None, facilitator=None,
                    verifier=None, live=True, envelope=None):
    signed = []

    def fake_signer(typed_data):
        signed.append(typed_data)
        return "0x" + "ab" * 65

    buyer = X402Buyer(WALLET, fake_signer, max_payment_usd=5.0)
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
# W-230 — ambiguous settle failure becomes an unreconciled proof
# ---------------------------------------------------------------------------


def test_settle_raise_after_broadcast_becomes_unreconciled(tmp_path):
    fac = SettleThenRaise()
    mw, signed, store = make_middleware(tmp_path, facilitator=fac)
    with pytest.raises(ConnectionError):
        mw.fetch_paid(URL, carry=carry())
    # The facilitator DID settle: $0.02 moved onchain (mock ledger).
    assert len(fac.spent_nonces) == 1
    # ...and the spend side must not pretend nothing happened: exactly
    # one durable UNRECONCILED proof, keyed by the spent nonce, that
    # counts toward the daily cap.
    records = store.all()
    assert len(records) == 1
    rec = records[0]
    assert rec["status"] == "settlement_unreconciled"
    assert rec["nonce"] == fac.last_nonce
    assert not rec["settle_success"]
    assert store.spent_today_usd() == pytest.approx(0.02)
    # Durable: a fresh store instance (process restart) still sees it.
    reopened = SpentProofStore(tmp_path / "spent_proofs.json")
    assert reopened.spent_today_usd() == pytest.approx(0.02)
    assert reopened.unreconciled_proofs()[0]["nonce"] == fac.last_nonce


def test_unreconciled_payment_blocks_repayment_until_reconciled(tmp_path):
    fac = SettleThenRaise()
    mw, signed, store = make_middleware(tmp_path, facilitator=fac)
    with pytest.raises(ConnectionError):
        mw.fetch_paid(URL, carry=carry())
    assert fac.settle_attempts == 1 and len(signed) == 1

    # Retry of the same logical payment: the journaled authorization
    # (same nonce) must be REFUSED before settle is re-attempted — no
    # second settle call, no fresh signature, cap count unchanged.
    with pytest.raises(SettlementNotVerified):
        mw.fetch_paid(URL, carry=carry())
    assert fac.settle_attempts == 1
    assert len(signed) == 1
    assert store.spent_today_usd() == pytest.approx(0.02)

    # Operator reconciles against chain state: the nonce was never
    # consumed (definitive), so the record clears and the journal is
    # un-wedged — a fresh attempt signs a NEW authorization and pays.
    nonce = store.all()[0]["nonce"]
    rec = mw.reconcile_unreconciled(nonce, settled=False)
    assert rec is not None and rec["nonce"] == nonce
    assert store.all() == []
    assert store.spent_today_usd() == 0.0
    mw._facilitator = MockFacilitator()
    out = mw.fetch_paid(URL, carry=carry())
    assert out["paid"] is True
    assert len(signed) == 2  # fresh signature, fresh nonce
    assert store.spent_today_usd() == pytest.approx(0.02)


def test_reconcile_unreconciled_as_settled_keeps_cap_count(tmp_path):
    fac = SettleThenRaise()
    mw, signed, store = make_middleware(tmp_path, facilitator=fac)
    with pytest.raises(ConnectionError):
        mw.fetch_paid(URL, carry=carry())
    nonce = store.all()[0]["nonce"]
    rec = mw.reconcile_unreconciled(nonce, settled=True, tx_hash=TX_HASH)
    assert rec is not None
    assert rec["status"] == "settlement_unverified"
    assert rec["settle_success"] is True
    assert rec["tx_hash"] == TX_HASH
    # Money moved: the amount stays counted toward the cap, and the
    # record no longer sits in the unreconciled queue.
    assert store.spent_today_usd() == pytest.approx(0.02)
    assert store.unreconciled_proofs() == []


def test_verify_rejection_releases_reservation_no_record(tmp_path):
    # The HTTP facilitator's /verify phase is provably pre-broadcast
    # (verify moves nothing; /settle is never called), so a rejection
    # there is a definitive no-settlement report: release, no proof.
    posts = []

    def post_fn(url, body):
        posts.append(url)
        if url.endswith("/verify"):
            return {"isValid": False, "invalidReason": "signature invalid"}
        raise AssertionError("/settle must not be called after verify rejects")

    client = HttpFacilitatorClient("https://facilitator.example",
                                   post_fn=post_fn)
    mw, signed, store = make_middleware(tmp_path, facilitator=client)
    with pytest.raises(SettlementRejected):
        mw.fetch_paid(URL, carry=carry())
    assert store.all() == []
    assert store.spent_today_usd() == 0.0
    # ...and a later healthy attempt is not blocked by the released hold.
    mw._facilitator = MockFacilitator()
    out = mw.fetch_paid(URL, carry=carry())
    assert out["paid"] is True


def test_verify_transport_failure_is_also_pre_broadcast(tmp_path):
    # A transport failure on /verify likewise precedes any broadcast:
    # the facilitator never reached /settle, so nothing can have moved.
    def post_fn(url, body):
        raise ConnectionError("facilitator down")

    client = HttpFacilitatorClient("https://facilitator.example",
                                   post_fn=post_fn)
    mw, signed, store = make_middleware(tmp_path, facilitator=client)
    with pytest.raises(SettlementRejected):
        mw.fetch_paid(URL, carry=carry())
    assert store.all() == []
    assert store.spent_today_usd() == 0.0


def test_settle_phase_transport_failure_is_ambiguous(tmp_path):
    # The mirror image: /verify passed, then /settle's response is
    # lost. That IS the W-230 ambiguity — the reservation must become
    # an unreconciled proof, never a silent release.
    def post_fn(url, body):
        if url.endswith("/verify"):
            return {"isValid": True}
        raise ConnectionError("response lost after broadcast")

    client = HttpFacilitatorClient("https://facilitator.example",
                                   post_fn=post_fn)
    mw, signed, store = make_middleware(tmp_path, facilitator=client)
    with pytest.raises(SettlementNotVerified) as excinfo:
        mw.fetch_paid(URL, carry=carry())
    assert not isinstance(excinfo.value, SettlementRejected)
    records = store.all()
    assert len(records) == 1
    assert records[0]["status"] == "settlement_unreconciled"
    assert store.spent_today_usd() == pytest.approx(0.02)


def test_settlement_rejected_is_a_settlement_not_verified():
    # Back-compat: existing callers catching SettlementNotVerified
    # (e.g. the hunt-77 HTTP facilitator tests) keep working.
    assert issubclass(SettlementRejected, SettlementNotVerified)


# ---------------------------------------------------------------------------
# W-231 — reservation expiry / reaper
# ---------------------------------------------------------------------------

# A fixed midday-UTC instant so clock travel never crosses a UTC day.
T0 = datetime(2026, 11, 29, 12, 0, 0, tzinfo=timezone.utc).timestamp()


@pytest.fixture
def clock(monkeypatch):
    state = {"t": T0}
    monkeypatch.setattr(time, "time", lambda: state["t"])
    return state


def _proof(**overrides):
    proof = {
        "url": URL,
        "amount_usd": 0.02,
        "amount_atomic": 20000,
        "asset": USDC_BASE_ADDRESS,
        "network": "eip155:8453",
        "pay_to": PAY_TO,
    }
    proof.update(overrides)
    return proof


def test_reservation_past_valid_before_reaped_and_frees_cap(tmp_path, clock):
    # PoC 78 scenario D, with the authorization's validBefore known:
    # once it passes, the authorization can NEVER settle — the stale
    # reservation is provably unsettled and must stop encumbering.
    store = SpentProofStore(tmp_path / "proofs.json")
    store.reserve(_proof(valid_before=int(T0) + 60), daily_cap_usd=0.03)
    with pytest.raises(DailyCapExceeded):
        store.reserve(_proof(valid_before=int(T0) + 60), daily_cap_usd=0.03)
    clock["t"] = T0 + 61
    result = store.reap_expired_reservations()
    assert result["dropped"] == 1 and result["converted"] == 0
    assert store.all() == []
    assert store.spent_today_usd() == 0.0
    store.reserve(_proof(valid_before=int(T0) + 600), daily_cap_usd=0.03)


def test_reservation_expired_unknown_validity_becomes_unreconciled(
        tmp_path, clock):
    # No validBefore on the record: after the bounded TTL the attempt
    # is presumed dead, but the authorization's validity is unknown —
    # fail closed: age into the W-230 unreconciled state (still
    # counted, still blocking) instead of vanishing silently.
    store = SpentProofStore(tmp_path / "proofs.json")
    store.reserve(_proof(), daily_cap_usd=0.03)
    clock["t"] = T0 + RESERVATION_TTL_SECONDS + 1
    result = store.reap_expired_reservations()
    assert result["converted"] == 1 and result["dropped"] == 0
    records = store.all()
    assert len(records) == 1
    assert records[0]["status"] == "settlement_unreconciled"
    assert store.spent_today_usd() == pytest.approx(0.02)
    with pytest.raises(DailyCapExceeded):
        store.reserve(_proof(), daily_cap_usd=0.03)


def test_reserve_lazily_reaps_provably_dead_reservation(tmp_path, clock):
    # No explicit reap call: the next reserve() itself reaps, so a
    # crashed process's dead reservation cannot block a later payment
    # in a fresh process.
    store = SpentProofStore(tmp_path / "proofs.json")
    store.reserve(_proof(valid_before=int(T0) + 60), daily_cap_usd=0.03)
    clock["t"] = T0 + 61
    store2 = SpentProofStore(tmp_path / "proofs.json")  # fresh process view
    store2.reserve(_proof(valid_before=int(T0) + 600), daily_cap_usd=0.03)
    records = store2.all()
    assert len(records) == 1
    assert records[0]["status"] == "reserved"


def test_fresh_reservation_survives_reap(tmp_path, clock):
    # The reaper must never disturb a live in-flight reservation
    # (W-229 semantics): well inside its validity, nothing changes.
    store = SpentProofStore(tmp_path / "proofs.json")
    store.reserve(_proof(valid_before=int(T0) + 600), daily_cap_usd=0.03)
    clock["t"] = T0 + 30
    result = store.reap_expired_reservations()
    assert result == {"dropped": 0, "converted": 0}
    assert store.all()[0]["status"] == "reserved"
    assert store.spent_today_usd() == pytest.approx(0.02)


def test_fetch_paid_reservation_carries_valid_before(tmp_path):
    # fetch_paid must stamp the reservation with the challenge's
    # validBefore so the W-231 expiry aligns with the authorization's
    # own lifetime; it survives conversion into the final proof.
    transport = FakeTransport()
    mw, signed, store = make_middleware(tmp_path, transport=transport)
    out = mw.fetch_paid(URL, carry=carry())
    assert out["paid"] is True
    expected = transport.body["accepts"][0]["validBefore"]
    assert store.all()[0]["valid_before"] == expected

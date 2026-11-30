"""W-233 — rail sweeper stale-claim reaper.

The W-232 fix (PR #773) claims a rail event atomically
(pending -> sweeping) before fulfilling it and releases the claim in
a ``finally`` block. A finally block only runs while the process
lives: a crash / kill / deploy restart mid-sweep strands the paid
event in 'sweeping' forever — 'sweeping' is not a sweep candidate
status and no TTL/reaper existed (red-team hunt 80, PoC
poc80_sweeper_claim_stranded.py).

The reaper runs at the head of every sweep pass: a 'sweeping' claim
older than the stale threshold is released back to the status it was
claimed from (compare-and-swap on status + claim timestamp, so a
live sweeper finishing concurrently is never double-fulfilled) and
the same pass then fulfils the event normally. A fresh claim is
never touched.

Hermetic: same canned _rpc_call stub pattern as
test_base44_rail_sweeper.py — zero network, zero keys.
"""
from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone

import pytest
from eth_account import Account as _Account
from eth_account.messages import encode_defunct as _encode_defunct

import sincor2.platform_payments as pp
import sincor2.rail_routes as rr
import sincor2.x402_payments as x402
from sincor2.governance.money_gate import reset_money_boundary

TX_HASH = "0x" + "ab" * 32

_PAYER_ACCT = _Account.from_key(
    "0xac0974bec39a17e36ba4a6b4d238ff944bacb478cbed5efcae784d7bf4f2ff80")
PAYER = _PAYER_ACCT.address
BUYER_EMAIL = "buyer@example.com"

# One hour: beyond any sane stale threshold, so the behavioural tests
# pin the stranding/repair semantics rather than a constant's value.
STALE_AGE_SECONDS = 3600.0
# Five seconds: a claim a live sweeper could plausibly still hold.
FRESH_AGE_SECONDS = 5.0


@pytest.fixture(autouse=True)
def _fresh_boundary():
    reset_money_boundary()
    yield
    reset_money_boundary()


@pytest.fixture()
def rail_env(tmp_path, monkeypatch):
    monkeypatch.setenv("ORDERS_DB_PATH", str(tmp_path / "orders.db"))
    monkeypatch.setenv("SINCOR_REVENUE_DB", str(tmp_path / "revenue.db"))
    monkeypatch.setenv("SINCOR_DATA_DIR", str(tmp_path / "data"))
    monkeypatch.setattr(
        "sincor2.treasury_inflow._LEDGER_PATH", tmp_path / "inflow.jsonl")
    monkeypatch.setattr("sincor2.agent_billing._log_path",
                        lambda: tmp_path / "platform_payments.jsonl")

    treasury = x402.get_resource("rail-pack-credentialing_launch")["treasury"]
    token_addr = pp.token_address("USDC")
    amount_atomic = 297_000_000

    def _fake_rpc(method, params, attempts=3):
        if method == "eth_getTransactionReceipt":
            assert params == [TX_HASH], params
            return {
                "status": "0x1",
                "blockNumber": hex(100),
                "logs": [{
                    "address": token_addr,
                    "topics": [
                        pp.TRANSFER_TOPIC,
                        "0x" + "0" * 24 + PAYER[2:],
                        "0x" + "0" * 24 + treasury[2:].lower(),
                    ],
                    "data": hex(amount_atomic),
                }],
            }
        if method == "eth_blockNumber":
            return hex(112)
        raise AssertionError(f"unexpected RPC method {method}")

    monkeypatch.setattr(pp, "_rpc_call", _fake_rpc)
    x402.init_x402_db()
    return {"tx_hash": TX_HASH, "payer": PAYER, "tmp": tmp_path}


@pytest.fixture()
def mock_comms(monkeypatch):
    sent = []
    queued = []

    def fake_send_email(self, to_email, to_name="", subject="",
                        html_content="", text_content=None, metadata=None):
        sent.append({"to": to_email, "subject": subject,
                     "html": html_content, "text": text_content})
        return {"status": "sent", "message_id": "msg-test-1"}

    class _FakeResult:
        id = "celery-job-test-1"

    def fake_apply_async(args=None, kwargs=None, queue=None, **kw):
        queued.append({"args": args, "kwargs": kwargs, "queue": queue})
        return _FakeResult()

    monkeypatch.setattr(
        "sincor2.email_sender.EmailSender.send_email", fake_send_email)
    monkeypatch.setattr(rr.fulfill_pack_agent, "apply_async", fake_apply_async)
    return {"sent": sent, "queued": queued}


@pytest.fixture(scope="module")
def rail_app():
    from flask import Flask

    app = Flask(__name__)
    app.config["TESTING"] = True
    rr.init_rail_routes(app)
    return app


def _checkout_and_verify(client):
    body = {"pack_sku": "credentialing_launch", "payer_wallet": PAYER,
            "buyer_email": BUYER_EMAIL}
    res = client.post("/rail/checkout", json=body)
    assert res.status_code == 402, res.get_data(as_text=True)
    payload = res.get_json()
    cid, rid = payload["challenge_id"], payload["resource_id"]
    sig = _PAYER_ACCT.sign_message(_encode_defunct(
        text=x402.challenge_bind_message(cid, rid, PAYER))).signature.hex()
    bound = x402.bind_challenge_payer(cid, PAYER, sig)
    assert bound.get("ownership_proven") is True, bound
    result = x402.verify_challenge(cid, TX_HASH, payer_wallet=PAYER,
                                   require_bound_challenge=True)
    assert result.get("ok"), result
    return cid


def _claim_paid_event(cid):
    event, is_new = rr._claim_rail_event(
        challenge_id=cid, pack_sku="credentialing_launch",
        payer_wallet=PAYER, tx_hash=TX_HASH, amount_usdc=297.0,
        buyer_email=BUYER_EMAIL)
    assert is_new
    rr._update_rail_event(event["event_id"], verified=1)
    rr._rail_event_merge_details(event["event_id"],
                                 {"buyer_email": BUYER_EMAIL})
    return event["event_id"]


def _age_claim(event_id, age_seconds):
    """Backdate the sweep claim stamp on an event, as if the claiming
    sweeper took it ``age_seconds`` ago."""
    details = rr._rail_event_details(event_id)
    claimed_at = (datetime.now(timezone.utc)
                  - timedelta(seconds=age_seconds)).isoformat()
    details["sweep_claimed_at"] = claimed_at
    rr._update_rail_event(event_id, details=json.dumps(details))
    return claimed_at


def _die_mid_sweep(event_id, from_status="pending", age_seconds=None):
    """Claim the event exactly as a sweep does, then simulate process
    death: the finally-release never runs. Optionally backdate the
    claim (the dead sweeper claimed it long ago)."""
    assert rr._claim_rail_event_for_sweep(event_id, from_status)
    assert rr._get_rail_event(event_id)["fulfillment_status"] == "sweeping"
    if age_seconds is not None:
        _age_claim(event_id, age_seconds)


class TestStaleClaimReaper:
    def test_stranded_event_is_reaped_and_fulfilled(
            self, rail_app, rail_env, mock_comms):
        """The hunt-80 stranding, repaired: a sweeper claimed the paid
        event an hour ago and died. The next sweep pass must release
        the stale claim and fulfil the event in the same pass."""
        client = rail_app.test_client()
        cid = _checkout_and_verify(client)
        event_id = _claim_paid_event(cid)
        _die_mid_sweep(event_id, age_seconds=STALE_AGE_SECONDS)

        summary = rr.sweep_unfulfilled_rail_events()
        # On the unfixed code this is the stranding itself: the sweep
        # never re-lists a 'sweeping' event, so fulfilled stays 0 and
        # the status assertion below never passes either.
        assert summary["fulfilled"] == 1, summary
        assert summary["reaped"] == 1, summary

        event = rr._get_rail_event(event_id)
        assert event["fulfillment_status"] == "delivered"
        assert event["finalized"] == 1
        # Fulfilled exactly once: one email, one deployment job.
        assert [m["to"] for m in mock_comms["sent"]] == [BUYER_EMAIL]
        assert len(mock_comms["queued"]) == 1

    def test_legacy_stranded_claim_without_timestamp_is_reaped(
            self, rail_app, rail_env, mock_comms):
        """Rows stranded by the pre-fix code carry no claim stamp at
        all (the W-232 claim never wrote one). They must heal too:
        post-fix claims always carry the stamp atomically, so a
        stamp-less 'sweeping' row has no live owner."""
        client = rail_app.test_client()
        cid = _checkout_and_verify(client)
        event_id = _claim_paid_event(cid)
        # Pre-fix stranding: status flipped directly, no stamp.
        rr._update_rail_event(event_id, fulfillment_status="sweeping")
        assert "sweep_claimed_at" not in rr._rail_event_details(event_id)

        summary = rr.sweep_unfulfilled_rail_events()
        assert summary["fulfilled"] == 1, summary
        assert summary["reaped"] == 1, summary
        assert rr._get_rail_event(event_id)["fulfillment_status"] == "delivered"
        assert [m["to"] for m in mock_comms["sent"]] == [BUYER_EMAIL]
        assert len(mock_comms["queued"]) == 1

    def test_reap_restores_the_pre_claim_status(
            self, rail_app, rail_env, mock_comms):
        """A claim taken from 'failed' is released back to 'failed',
        not blindly to 'pending'; a normal sweep then fulfils it."""
        client = rail_app.test_client()
        cid = _checkout_and_verify(client)
        event_id = _claim_paid_event(cid)
        rr._update_rail_event(event_id, fulfillment_status="failed")
        _die_mid_sweep(event_id, from_status="failed",
                       age_seconds=STALE_AGE_SECONDS)

        reaped = rr._reap_stale_sweep_claims()
        assert reaped == 1
        event = rr._get_rail_event(event_id)
        assert event["fulfillment_status"] == "failed"
        # The claim stamp is gone with the claim.
        assert "sweep_claimed_at" not in rr._rail_event_details(event_id)

        summary = rr.sweep_unfulfilled_rail_events()
        assert summary["fulfilled"] == 1, summary
        assert rr._get_rail_event(event_id)["fulfillment_status"] == "delivered"
        assert [m["to"] for m in mock_comms["sent"]] == [BUYER_EMAIL]

    def test_fresh_claim_is_never_reaped(
            self, rail_app, rail_env, mock_comms):
        """A claim seconds old may belong to a live sweeper: the
        reaper must not touch it, and the owner's own release path
        still works afterwards."""
        client = rail_app.test_client()
        cid = _checkout_and_verify(client)
        event_id = _claim_paid_event(cid)
        _die_mid_sweep(event_id, age_seconds=FRESH_AGE_SECONDS)

        assert rr._reap_stale_sweep_claims() == 0
        summary = rr.sweep_unfulfilled_rail_events()
        assert summary["reaped"] == 0, summary
        assert summary["fulfilled"] == 0, summary
        assert rr._get_rail_event(event_id)["fulfillment_status"] == "sweeping"
        assert mock_comms["sent"] == [] and mock_comms["queued"] == []

        # The (live) owner finishes without a terminal write and its
        # finally hands the claim back; a later sweep fulfils once.
        rr._update_rail_event(event_id, fulfillment_status="pending")
        second = rr.sweep_unfulfilled_rail_events()
        assert second["fulfilled"] == 1, second
        assert [m["to"] for m in mock_comms["sent"]] == [BUYER_EMAIL]
        assert len(mock_comms["queued"]) == 1

    def test_threshold_boundary(self, rail_app, rail_env, mock_comms):
        """Just under the stale threshold: kept. Just over: reaped."""
        client = rail_app.test_client()
        cid = _checkout_and_verify(client)
        event_id = _claim_paid_event(cid)
        _die_mid_sweep(event_id)

        _age_claim(event_id, rr._SWEEP_CLAIM_STALE_SECONDS - 30)
        assert rr._reap_stale_sweep_claims() == 0
        assert rr._get_rail_event(event_id)["fulfillment_status"] == "sweeping"

        _age_claim(event_id, rr._SWEEP_CLAIM_STALE_SECONDS + 30)
        assert rr._reap_stale_sweep_claims() == 1
        assert rr._get_rail_event(event_id)["fulfillment_status"] == "pending"


class TestReaperCompareAndSwap:
    def test_release_refused_after_owner_writes_terminal_status(
            self, rail_app, rail_env, mock_comms):
        """The owner finished (delivered) between the reaper's read
        and its release: the CAS must refuse and leave the row alone."""
        client = rail_app.test_client()
        cid = _checkout_and_verify(client)
        event_id = _claim_paid_event(cid)
        _die_mid_sweep(event_id)
        claimed_at = _age_claim(event_id, STALE_AGE_SECONDS)

        # Owner completes first.
        rr._update_rail_event(event_id, fulfillment_status="delivered")

        assert rr._release_sweep_claim(event_id, claimed_at, "pending") is False
        assert rr._get_rail_event(event_id)["fulfillment_status"] == "delivered"

    def test_release_refused_after_a_new_sweep_reclaims(
            self, rail_app, rail_env, mock_comms):
        """The stale claim was already released and a NEW sweeper
        claimed the event (fresh stamp): a reaper still holding the
        old stamp must not release the live claim."""
        client = rail_app.test_client()
        cid = _checkout_and_verify(client)
        event_id = _claim_paid_event(cid)
        _die_mid_sweep(event_id)
        old_stamp = _age_claim(event_id, STALE_AGE_SECONDS)

        # First reaper releases; a new sweep claims immediately.
        assert rr._release_sweep_claim(event_id, old_stamp, "pending") is True
        assert rr._claim_rail_event_for_sweep(event_id, "pending")
        new_details = rr._rail_event_details(event_id)
        assert new_details.get("sweep_claimed_at") != old_stamp

        # A second, lagging reaper with the old stamp loses the race.
        assert rr._release_sweep_claim(event_id, old_stamp, "pending") is False
        assert rr._get_rail_event(event_id)["fulfillment_status"] == "sweeping"

    def test_concurrent_sweeps_with_stale_claim_fulfil_exactly_once(
            self, rail_app, rail_env, mock_comms):
        """Two sweep passes race over one stale-claimed event: reaper
        vs reaper, claim vs claim — the event is fulfilled once."""
        import threading

        client = rail_app.test_client()
        cid = _checkout_and_verify(client)
        event_id = _claim_paid_event(cid)
        _die_mid_sweep(event_id, age_seconds=STALE_AGE_SECONDS)

        barrier = threading.Barrier(2)
        summaries, errors = [], []

        def run_sweep():
            try:
                barrier.wait(timeout=10)
                summaries.append(rr.sweep_unfulfilled_rail_events())
            except Exception as exc:  # collected, asserted below
                errors.append(exc)

        threads = [threading.Thread(target=run_sweep) for _ in range(2)]
        for t in threads:
            t.start()
        for t in threads:
            t.join(timeout=60)

        assert errors == []
        assert len(summaries) == 2
        assert sum(s["fulfilled"] for s in summaries) == 1, summaries
        assert sum(s["reaped"] for s in summaries) == 1, summaries
        assert [m["to"] for m in mock_comms["sent"]] == [BUYER_EMAIL]
        assert len(mock_comms["queued"]) == 1
        event = rr._get_rail_event(event_id)
        assert event["fulfillment_status"] == "delivered"
        assert event["finalized"] == 1

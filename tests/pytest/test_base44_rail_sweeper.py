"""Base44 fix #8 — rail fulfilment outbox sweeper.

Audit R1: fulfilment was inline in the settle request; a crash after
the tx claim left a paid order claimed-but-incomplete until the buyer
re-settled with a payer proof. The sweeper completes fulfilment
server-side for paid-but-unfulfilled rail events:

* crash-after-claim recovery (event claimed + verified, no intake yet);
* delivery email goes to the email recorded at claim time;
* idempotent — a second sweep is a no-op (no duplicate email/job);
* unverified events are never fulfilled;
* orphaned pack challenges (settle died before the event claim) are
  claimed and fulfilled from the challenge store's verification record;
* gate_denied events stay denied while the money gate denies.

Hermetic: same canned _rpc_call stub pattern as test_rail_routes.py —
zero network, zero keys, nothing broadcast.
"""
from __future__ import annotations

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

    def _receipt(payer=PAYER):
        return {
            "status": "0x1",
            "blockNumber": hex(100),
            "logs": [{
                "address": token_addr,
                "topics": [
                    pp.TRANSFER_TOPIC,
                    "0x" + "0" * 24 + payer[2:],
                    "0x" + "0" * 24 + treasury[2:].lower(),
                ],
                "data": hex(amount_atomic),
            }],
        }

    def _fake_rpc(method, params, attempts=3):
        if method == "eth_getTransactionReceipt":
            if params == [TX_HASH]:
                return _receipt(PAYER)
            raise AssertionError(f"unexpected tx hash {params}")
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


def _bind_challenge(challenge_id, resource_id, wallet):
    sig = _PAYER_ACCT.sign_message(_encode_defunct(
        text=x402.challenge_bind_message(
            challenge_id, resource_id, _PAYER_ACCT.address))).signature.hex()
    bound = x402.bind_challenge_payer(challenge_id, _PAYER_ACCT.address, sig)
    assert bound.get("ownership_proven") is True, bound
    return bound


def _checkout(client, sku="credentialing_launch", **kw):
    body = {"pack_sku": sku, "payer_wallet": PAYER}
    body.update(kw)
    res = client.post("/rail/checkout", json=body)
    assert res.status_code == 402, res.get_data(as_text=True)
    payload = res.get_json()
    _bind_challenge(payload["challenge_id"], payload["resource_id"],
                    body["payer_wallet"])
    return payload["challenge_id"]


def _verify_challenge(cid):
    """Drive the x402 fulfill (the on-chain verify) without the rail
    settle — this is where a crashed settle leaves the world."""
    result = x402.verify_challenge(cid, TX_HASH, payer_wallet=PAYER,
                                   require_bound_challenge=True)
    assert result.get("ok"), result
    return result


def _claim_paid_event(cid, *, verified=1):
    """Claim the rail event + mark paid, then 'crash' (no fulfilment)."""
    event, is_new = rr._claim_rail_event(
        challenge_id=cid, pack_sku="credentialing_launch",
        payer_wallet=PAYER, tx_hash=TX_HASH, amount_usdc=297.0,
        buyer_email=BUYER_EMAIL)
    assert is_new
    rr._update_rail_event(event["event_id"], verified=verified)
    rr._rail_event_merge_details(event["event_id"],
                                 {"buyer_email": BUYER_EMAIL})
    return event["event_id"]


class TestCrashAfterClaimRecovery:
    def test_sweeper_fulfills_paid_but_unfulfilled_event(
            self, rail_app, rail_env, mock_comms):
        client = rail_app.test_client()
        cid = _checkout(client, buyer_email=BUYER_EMAIL)
        _verify_challenge(cid)
        event_id = _claim_paid_event(cid)

        # Nothing fulfilled yet: no email, no deployment job.
        assert mock_comms["sent"] == [] and mock_comms["queued"] == []
        assert rr._get_rail_event(event_id)["fulfillment_status"] == "pending"

        summary = rr.sweep_unfulfilled_rail_events()
        assert summary["ok"] is True
        assert summary["fulfilled"] == 1, summary

        event = rr._get_rail_event(event_id)
        assert event["fulfillment_status"] == "delivered"
        assert event["finalized"] == 1
        # Delivery email went to the email recorded at claim time.
        assert [m["to"] for m in mock_comms["sent"]] == [BUYER_EMAIL]
        # Deployment job queued exactly once.
        assert len(mock_comms["queued"]) == 1

    def test_sweeper_rerun_is_noop(self, rail_app, rail_env, mock_comms):
        client = rail_app.test_client()
        cid = _checkout(client, buyer_email=BUYER_EMAIL)
        _verify_challenge(cid)
        _claim_paid_event(cid)

        first = rr.sweep_unfulfilled_rail_events()
        assert first["fulfilled"] == 1
        sent_after_first = len(mock_comms["sent"])
        queued_after_first = len(mock_comms["queued"])

        second = rr.sweep_unfulfilled_rail_events()
        assert second["candidates"] == 0, second
        assert len(mock_comms["sent"]) == sent_after_first
        assert len(mock_comms["queued"]) == queued_after_first

    def test_unverified_event_is_never_fulfilled(
            self, rail_app, rail_env, mock_comms):
        client = rail_app.test_client()
        cid = _checkout(client, buyer_email=BUYER_EMAIL)
        # Claimed but the payment was never verified anywhere (the
        # challenge is still pending in the x402 store).
        event_id = _claim_paid_event(cid, verified=0)

        summary = rr.sweep_unfulfilled_rail_events()
        assert summary["fulfilled"] == 0
        result = [r for r in summary["results"]
                  if r["event_id"] == event_id][0]
        assert result["error"] == "payment_not_verified"
        assert rr._get_rail_event(event_id)["fulfillment_status"] == "pending"
        assert mock_comms["sent"] == [] and mock_comms["queued"] == []

    def test_lost_verified_flag_recovered_from_challenge_store(
            self, rail_app, rail_env, mock_comms):
        """Crash between the x402 fulfill and the verified-flag write:
        the challenge store's fulfilled row is the verification record."""
        client = rail_app.test_client()
        cid = _checkout(client, buyer_email=BUYER_EMAIL)
        _verify_challenge(cid)
        event_id = _claim_paid_event(cid, verified=0)

        summary = rr.sweep_unfulfilled_rail_events()
        assert summary["fulfilled"] == 1, summary
        event = rr._get_rail_event(event_id)
        assert event["verified"] == 1
        assert event["fulfillment_status"] == "delivered"


class TestOverlappingSweepsW232:
    """W-232 regression (red-team hunt 79): two sweeps overlapping on
    the same pending event both fulfilled it — the deployment job was
    deduped by _finalize_once, but the delivery email was sent TWICE
    (no atomic claim before _fulfill_rail_pack, and the email's sent
    flag was only written after the send). The fix claims the event
    atomically (pending -> sweeping, one winner) and persists the
    email-sent flag before sending."""

    def test_concurrent_sweeps_send_exactly_one_email(
            self, rail_app, rail_env, mock_comms):
        import threading

        client = rail_app.test_client()
        cid = _checkout(client, buyer_email=BUYER_EMAIL)
        _verify_challenge(cid)
        event_id = _claim_paid_event(cid)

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
        # The event was fulfilled exactly once across BOTH sweeps.
        assert sum(s["fulfilled"] for s in summaries) == 1, summaries
        # Exactly one delivery email, exactly one deployment job.
        assert [m["to"] for m in mock_comms["sent"]] == [BUYER_EMAIL]
        assert len(mock_comms["queued"]) == 1
        event = rr._get_rail_event(event_id)
        assert event["fulfillment_status"] == "delivered"
        assert event["finalized"] == 1

    def test_failed_attempt_releases_the_claim(
            self, rail_app, rail_env, mock_comms):
        """A sweep that cannot fulfil (payment not yet verified on
        file) must hand the claim back: the event returns to 'pending'
        and a later sweep — once the verification record exists —
        fulfils it, still exactly once."""
        client = rail_app.test_client()
        cid = _checkout(client, buyer_email=BUYER_EMAIL)
        event_id = _claim_paid_event(cid, verified=0)

        first = rr.sweep_unfulfilled_rail_events()
        assert first["fulfilled"] == 0
        assert rr._get_rail_event(event_id)["fulfillment_status"] == "pending"
        assert mock_comms["sent"] == [] and mock_comms["queued"] == []

        _verify_challenge(cid)
        second = rr.sweep_unfulfilled_rail_events()
        assert second["fulfilled"] == 1, second
        assert [m["to"] for m in mock_comms["sent"]] == [BUYER_EMAIL]
        assert len(mock_comms["queued"]) == 1
        assert rr._get_rail_event(event_id)["fulfillment_status"] == "delivered"


class TestOrphanedChallengeRecovery:
    def test_orphaned_fulfilled_challenge_is_claimed_and_fulfilled(
            self, rail_app, rail_env, mock_comms):
        """Settle died after the x402 fulfill but before the rail event
        claim — no outbox row exists at all."""
        client = rail_app.test_client()
        cid = _checkout(client)  # wallet-native: no buyer email
        _verify_challenge(cid)
        assert rr._get_rail_event(f"rail-{cid}") is None

        summary = rr.sweep_unfulfilled_rail_events()
        assert summary["fulfilled"] == 1, summary

        event = rr._get_rail_event(f"rail-{cid}")
        assert event is not None
        assert event["fulfillment_status"] == "delivered"
        assert len(mock_comms["queued"]) == 1
        # No buyer email was ever recorded — no email is sent.
        assert mock_comms["sent"] == []

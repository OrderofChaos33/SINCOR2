"""Audit fix 1a/1b (2026-11-29) — txHash binding on /api/a2a.

Founder acceptance checklist covered here:
- Replay a valid txHash on the same skill -> idempotent return of the
  original task (same caller + same quote), never a second execution.
- Replay on a higher-priced skill -> HTTP 409 conflict.
- Replay from a different caller -> HTTP 409 conflict.
- Sender mismatch (someone else's transfer) -> rejected.
- Confirmation depth below the floor -> rejected.
- Quote binding: unknown / expired / skill / amount / caller / digest
  mismatches are rejected at reservation time.
- The consumed-tx registry claim and the payment record land atomically
  (claim_system "a2a"), keyed on normalized txHash + chain_id.
"""

import os
import time
import uuid

import pytest
from eth_account import Account
from eth_account.messages import encode_defunct

import sincor2.a2a_integration as ai
from sincor2 import a2a_payment_binding as binding

CHAIN_ID = ai.CHAIN_ID
TREASURY = ai.TREASURY_WALLET


@pytest.fixture
def binding_db(monkeypatch, tmp_path):
    path = str(tmp_path / "binding.db")
    monkeypatch.setenv("SINCOR_A2A_BINDING_DB_PATH", path)
    return path


def _details(sender: str, amount: int, confirmations: int = 5,
             total: int = None):
    return {
        "tx_hash": "0x" + "00" * 32,
        "block_number": 100,
        "confirmations": confirmations,
        "total_wei": amount if total is None else total,
        "sender_totals": {sender.lower(): amount},
        "verified_transfer": True,
        "verification": "onchain",
    }


def _stub_chain(monkeypatch, details_by_tx):
    def _fn(cls, tx, expected_to=TREASURY):
        entry = details_by_tx[tx.lower()]
        if isinstance(entry, Exception):
            raise entry
        if entry is None:
            return None
        out = dict(entry)
        out["tx_hash"] = tx
        return out

    monkeypatch.setattr(
        ai.PaymentVerifier, "verified_transfer_details", classmethod(_fn))


def _auth_params(acct, caller_id: str, skill_id: str) -> dict:
    ts = int(time.time())
    nonce = uuid.uuid4().hex
    message = (
        "SINCOR-A2A task-create\n"
        f"agent_id:{caller_id}\n"
        f"skill_id:{skill_id}\n"
        f"timestamp:{ts}\n"
        f"nonce:{nonce}"
    )
    sig = "0x" + acct.sign_message(encode_defunct(text=message)).signature.hex()
    return {
        "ownerWallet": acct.address,
        "authSignature": sig,
        "authTimestamp": ts,
        "authNonce": nonce,
    }


def _send(client, acct, skill_id, tx_hash, caller_id="binding-test",
          quote_id=None, input_text="Run the job", extra=None):
    params = {
        "skillId": skill_id,
        "callerId": caller_id,
        "txHash": tx_hash,
        "message": {"parts": [{"text": input_text}]},
        **_auth_params(acct, caller_id, skill_id),
    }
    if quote_id:
        params["quoteId"] = quote_id
    if extra:
        params.update(extra)
    return client.post("/api/a2a", json={
        "jsonrpc": "2.0", "id": 7, "method": "message/send",
        "params": params,
    })


def _tx() -> str:
    return "0x" + uuid.uuid4().hex + uuid.uuid4().hex


# ---------------------------------------------------------------------------
# Binding-module unit tests (reservation / quote / registry atomicity)
# ---------------------------------------------------------------------------

def test_reserve_consumes_atomically_and_replay_same_ref_is_idempotent(
        binding_db):
    import sqlite3

    tx = _tx()
    quote = binding.issue_quote(
        skill_id="skill-a", amount_wei=100, chain_id=CHAIN_ID,
        caller_wallet="0x" + "aa" * 20)
    res = binding.reserve_payment(
        tx_hash=tx, chain_id=CHAIN_ID, skill_id="skill-a",
        caller_wallet="0x" + "aa" * 20, amount_wei=100,
        quote_id=quote["quote_id"])
    assert res["outcome"] == "reserved"
    assert res["payment"]["state"] == binding.STATE_RESERVED

    # The shared registry claim landed in the SAME transaction/store.
    conn = sqlite3.connect(binding_db)
    conn.row_factory = sqlite3.Row
    row = conn.execute(
        "SELECT * FROM consumed_onchain_txs WHERE tx_hash = ?",
        (tx,)).fetchone()
    assert row is not None
    assert row["claim_system"] == "a2a"
    assert row["claim_ref"] == quote["quote_id"]
    conn.close()

    again = binding.reserve_payment(
        tx_hash=tx, chain_id=CHAIN_ID, skill_id="skill-a",
        caller_wallet="0x" + "aa" * 20, amount_wei=100,
        quote_id=quote["quote_id"])
    assert again["outcome"] == "already_reserved"


def test_reserve_conflict_different_caller(binding_db):
    tx = _tx()
    binding.reserve_payment(
        tx_hash=tx, chain_id=CHAIN_ID, skill_id="skill-a",
        caller_wallet="0x" + "aa" * 20, amount_wei=100,
        payload_digest="d1")
    with pytest.raises(binding.PaymentBindingError) as ei:
        binding.reserve_payment(
            tx_hash=tx, chain_id=CHAIN_ID, skill_id="skill-a",
            caller_wallet="0x" + "bb" * 20, amount_wei=100,
            payload_digest="d1")
    assert ei.value.kind == "conflict"


def test_reserve_conflict_different_quote_and_skill(binding_db):
    tx = _tx()
    q1 = binding.issue_quote(skill_id="skill-a", amount_wei=100,
                             chain_id=CHAIN_ID)
    q2 = binding.issue_quote(skill_id="skill-b", amount_wei=200,
                             chain_id=CHAIN_ID)
    binding.reserve_payment(
        tx_hash=tx, chain_id=CHAIN_ID, skill_id="skill-a",
        caller_wallet="0x" + "aa" * 20, amount_wei=100,
        quote_id=q1["quote_id"])
    with pytest.raises(binding.PaymentBindingError) as ei:
        binding.reserve_payment(
            tx_hash=tx, chain_id=CHAIN_ID, skill_id="skill-b",
            caller_wallet="0x" + "aa" * 20, amount_wei=200,
            quote_id=q2["quote_id"])
    assert ei.value.kind == "conflict"


def test_reserve_quote_validation(binding_db):
    tx = _tx()
    with pytest.raises(binding.PaymentBindingError) as ei:
        binding.reserve_payment(
            tx_hash=tx, chain_id=CHAIN_ID, skill_id="skill-a",
            caller_wallet="0x" + "aa" * 20, amount_wei=100,
            quote_id="q_missing")
    assert ei.value.kind == "quote_not_found"

    expired = binding.issue_quote(skill_id="skill-a", amount_wei=100,
                                  chain_id=CHAIN_ID)
    import sqlite3
    with sqlite3.connect(binding_db) as conn:
        conn.execute(
            "UPDATE a2a_quotes SET expires_at = ? WHERE quote_id = ?",
            (time.time() - 1, expired["quote_id"]))
        conn.commit()
    with pytest.raises(binding.PaymentBindingError) as ei:
        binding.reserve_payment(
            tx_hash=tx, chain_id=CHAIN_ID, skill_id="skill-a",
            caller_wallet="0x" + "aa" * 20, amount_wei=100,
            quote_id=expired["quote_id"])
    assert ei.value.kind == "quote_expired"

    q = binding.issue_quote(
        skill_id="skill-a", amount_wei=100, chain_id=CHAIN_ID,
        caller_wallet="0x" + "aa" * 20, payload_digest="dg1")
    for overrides in (
        dict(skill_id="skill-b", amount_wei=100),
        dict(skill_id="skill-a", amount_wei=101),
        dict(skill_id="skill-a", amount_wei=100,
             caller_wallet="0x" + "bb" * 20),
        dict(skill_id="skill-a", amount_wei=100,
             payload_digest="dg2"),
    ):
        call = dict(tx_hash=_tx(), chain_id=CHAIN_ID,
                    caller_wallet="0x" + "aa" * 20,
                    quote_id=q["quote_id"])
        call.update(overrides)
        with pytest.raises(binding.PaymentBindingError) as ei:
            binding.reserve_payment(**call)
        assert ei.value.kind == "quote_mismatch", overrides


def test_reserve_normalizes_tx_hash(binding_db):
    tx = _tx()
    binding.reserve_payment(
        tx_hash=tx.upper().replace("0X", "0x"), chain_id=CHAIN_ID,
        skill_id="skill-a", caller_wallet="0x" + "aa" * 20,
        amount_wei=100, payload_digest="d")
    assert binding.get_payment(tx, CHAIN_ID) is not None
    assert binding.get_payment(tx.upper(), CHAIN_ID) is not None


def test_sender_totals_grouping():
    from sincor2.payment_verifier import PaymentVerifier as Bound

    topic = Bound._TRANSFER_TOPIC

    def pad(a):
        return "0x" + "00" * 12 + a[2:].lower()

    a1, a2 = "0x" + "11" * 20, "0x" + "22" * 20
    logs = [
        {"address": ai.AXIOM_CONTRACT,
         "topics": [topic, pad(a1), pad(TREASURY)], "data": hex(30)},
        {"address": ai.AXIOM_CONTRACT,
         "topics": [topic, pad(a2), pad(TREASURY)], "data": hex(50)},
        {"address": ai.AXIOM_CONTRACT,
         "topics": [topic, pad(a1), pad(TREASURY)], "data": hex(12)},
        {"address": ai.AXIOM_CONTRACT,
         "topics": [topic, pad(a1), pad(a2)], "data": hex(99)},
    ]
    totals = Bound._sum_transfer_value_by_sender(logs, TREASURY)
    assert totals == {a1: 42, a2: 50}


def test_bound_verifier_details_confirmation_depth(monkeypatch):
    from sincor2.payment_verifier import PaymentVerifier as Bound

    monkeypatch.setenv("FLASK_ENV", "production")
    # Base44 fix #1 migration: production path = no simulated opt-in
    # (conftest arms PAYMENT_VERIFY_SIMULATED=1 for the harness).
    monkeypatch.delenv("PAYMENT_VERIFY_SIMULATED", raising=False)
    topic = Bound._TRANSFER_TOPIC

    def pad(a):
        return "0x" + "00" * 12 + a[2:].lower()

    sender = "0x" + "11" * 20
    receipt = {
        "status": "0x1",
        "blockNumber": "0x64",  # block 100
        "logs": [{"address": ai.AXIOM_CONTRACT,
                  "topics": [topic, pad(sender), pad(TREASURY)],
                  "data": hex(10**18)}],
    }
    monkeypatch.setattr(
        Bound, "_fetch_receipt_urllib",
        classmethod(lambda cls, url, tx: receipt))
    monkeypatch.setattr(
        Bound, "_fetch_block_number",
        classmethod(lambda cls, url: 103))
    details = Bound.verified_transfer_details("0x" + "ab" * 32)
    assert details["confirmations"] == 4
    assert details["total_wei"] == 10**18
    assert details["sender_totals"] == {sender: 10**18}


# ---------------------------------------------------------------------------
# HTTP send-level tests (production payment gate)
# ---------------------------------------------------------------------------

def test_paid_send_with_quote_consumes_once(client, monkeypatch,
                                            binding_db):
    monkeypatch.setenv("FLASK_ENV", "production")
    # Base44 fix #1 migration: production path = no simulated opt-in
    # (conftest arms PAYMENT_VERIFY_SIMULATED=1 for the harness).
    monkeypatch.delenv("PAYMENT_VERIFY_SIMULATED", raising=False)
    acct = Account.create()
    skill_id = "compliance-sbom"
    price = ai._price_engine.get_price(skill_id)

    qresp = client.get(f"/api/a2a/quote?skill_id={skill_id}")
    assert qresp.status_code == 200
    quote_id = qresp.get_json()["quote_id"]
    assert quote_id

    tx = _tx()
    _stub_chain(monkeypatch, {tx: _details(acct.address, price)})
    resp = _send(client, acct, skill_id, tx, quote_id=quote_id)
    assert resp.status_code == 200
    payload = resp.get_json()
    assert "result" in payload, payload
    payment = binding.get_payment(tx, CHAIN_ID)
    assert payment is not None
    assert payment["caller_wallet"] == acct.address.lower()
    assert payment["skill_id"] == skill_id
    assert payment["state"] in (
        binding.STATE_CONSUMED, binding.STATE_SETTLED)
    task = ai._get_task(payload["result"]["id"])
    assert task.axm_paid == price


def test_replay_same_skill_returns_existing_task(client, monkeypatch,
                                                 binding_db):
    monkeypatch.setenv("FLASK_ENV", "production")
    # Base44 fix #1 migration: production path = no simulated opt-in
    # (conftest arms PAYMENT_VERIFY_SIMULATED=1 for the harness).
    monkeypatch.delenv("PAYMENT_VERIFY_SIMULATED", raising=False)
    acct = Account.create()
    skill_id = "compliance-sbom"
    price = ai._price_engine.get_price(skill_id)
    tx = _tx()
    _stub_chain(monkeypatch, {tx: _details(acct.address, price)})

    first = _send(client, acct, skill_id, tx)
    assert first.status_code == 200
    task_id = first.get_json()["result"]["id"]

    second = _send(client, acct, skill_id, tx)
    assert second.status_code == 200
    assert second.get_json()["result"]["id"] == task_id


def test_replay_different_caller_409(client, monkeypatch, binding_db):
    monkeypatch.setenv("FLASK_ENV", "production")
    # Base44 fix #1 migration: production path = no simulated opt-in
    # (conftest arms PAYMENT_VERIFY_SIMULATED=1 for the harness).
    monkeypatch.delenv("PAYMENT_VERIFY_SIMULATED", raising=False)
    acct_a, acct_b = Account.create(), Account.create()
    skill_id = "compliance-sbom"
    price = ai._price_engine.get_price(skill_id)
    tx = _tx()
    _stub_chain(monkeypatch, {tx: _details(acct_a.address, price)})

    first = _send(client, acct_a, skill_id, tx)
    assert first.status_code == 200

    replay = _send(client, acct_b, skill_id, tx)
    assert replay.status_code == 409
    err = replay.get_json()["error"]
    assert err["data"]["error"] == "conflict"


def test_replay_higher_priced_skill_409(client, monkeypatch, binding_db):
    monkeypatch.setenv("FLASK_ENV", "production")
    # Base44 fix #1 migration: production path = no simulated opt-in
    # (conftest arms PAYMENT_VERIFY_SIMULATED=1 for the harness).
    monkeypatch.delenv("PAYMENT_VERIFY_SIMULATED", raising=False)
    acct = Account.create()
    cheap_skill, dear_skill = "content-blog", "compliance-sbom"
    cheap_price = ai._price_engine.get_price(cheap_skill)
    dear_price = ai._price_engine.get_price(dear_skill)
    if not cheap_price < dear_price:
        pytest.skip("need content-blog priced below compliance-sbom")
    tx = _tx()
    _stub_chain(monkeypatch, {tx: _details(acct.address, cheap_price)})

    first = _send(client, acct, cheap_skill, tx,
                  input_text="Run compliance scan")
    assert first.status_code == 200
    assert "result" in first.get_json()
    replay = _send(client, acct, dear_skill, tx,
                   input_text="Run compliance scan")
    assert replay.status_code == 409
    assert replay.get_json()["error"]["data"]["error"] == "conflict"


def test_sender_mismatch_rejected(client, monkeypatch, binding_db):
    monkeypatch.setenv("FLASK_ENV", "production")
    # Base44 fix #1 migration: production path = no simulated opt-in
    # (conftest arms PAYMENT_VERIFY_SIMULATED=1 for the harness).
    monkeypatch.delenv("PAYMENT_VERIFY_SIMULATED", raising=False)
    acct, stranger = Account.create(), Account.create()
    skill_id = "compliance-sbom"
    price = ai._price_engine.get_price(skill_id)
    tx = _tx()
    _stub_chain(monkeypatch, {tx: _details(stranger.address, price)})
    resp = _send(client, acct, skill_id, tx)
    assert resp.status_code == 403
    assert resp.get_json()["error"]["data"]["error"] == "sender_mismatch"
    assert binding.get_payment(tx, CHAIN_ID) is None


def test_confirmation_depth_rejected(client, monkeypatch, binding_db):
    monkeypatch.setenv("FLASK_ENV", "production")
    # Base44 fix #1 migration: production path = no simulated opt-in
    # (conftest arms PAYMENT_VERIFY_SIMULATED=1 for the harness).
    monkeypatch.delenv("PAYMENT_VERIFY_SIMULATED", raising=False)
    acct = Account.create()
    skill_id = "compliance-sbom"
    price = ai._price_engine.get_price(skill_id)
    tx = _tx()
    _stub_chain(monkeypatch, {
        tx: _details(acct.address, price, confirmations=0)})
    resp = _send(client, acct, skill_id, tx)
    payload = resp.get_json()
    assert payload["error"]["data"]["error"] == "confirmation_depth"
    assert binding.get_payment(tx, CHAIN_ID) is None


def test_unverified_tx_rejected(client, monkeypatch, binding_db):
    monkeypatch.setenv("FLASK_ENV", "production")
    # Base44 fix #1 migration: production path = no simulated opt-in
    # (conftest arms PAYMENT_VERIFY_SIMULATED=1 for the harness).
    monkeypatch.delenv("PAYMENT_VERIFY_SIMULATED", raising=False)
    acct = Account.create()
    skill_id = "compliance-sbom"
    tx = _tx()
    _stub_chain(monkeypatch, {tx: None})
    monkeypatch.setattr(
        ai.PaymentVerifier, "is_verified",
        classmethod(lambda cls, t, amt, expected_to=TREASURY: False))
    resp = _send(client, acct, skill_id, tx)
    assert resp.get_json()["error"]["code"] == -32001
    assert binding.get_payment(tx, CHAIN_ID) is None


# ---------------------------------------------------------------------------
# Fix 3 — idempotency wiring + terminal credit_due state
# ---------------------------------------------------------------------------

@pytest.fixture
def idem_store(monkeypatch, tmp_path):
    from sincor2 import a2a_idempotency as idem

    monkeypatch.setenv(
        "SINCOR_IDEMPOTENCY_DB_PATH", str(tmp_path / "idem.db"))
    idem.reset_idempotency_store()
    yield idem.idempotency_store()
    idem.reset_idempotency_store()


def _send_keyed(client, acct, skill_id, tx_hash, key, **kw):
    params = {
        "skillId": skill_id,
        "callerId": "binding-test",
        "txHash": tx_hash,
        "message": {"parts": [{"text": kw.get("input_text",
                                              "Run the job")}]},
        **_auth_params(acct, "binding-test", skill_id),
    }
    return client.post("/api/a2a", json={
        "jsonrpc": "2.0", "id": 7, "method": "message/send",
        "params": params,
    }, headers={"Idempotency-Key": key})


def test_idempotency_key_replay_returns_cached_result(
        client, monkeypatch, binding_db, idem_store):
    monkeypatch.setenv("FLASK_ENV", "production")
    # Base44 fix #1 migration: production path = no simulated opt-in
    # (conftest arms PAYMENT_VERIFY_SIMULATED=1 for the harness).
    monkeypatch.delenv("PAYMENT_VERIFY_SIMULATED", raising=False)
    acct = Account.create()
    skill_id = "compliance-sbom"
    price = ai._price_engine.get_price(skill_id)
    tx = _tx()
    _stub_chain(monkeypatch, {tx: _details(acct.address, price)})

    first = _send_keyed(client, acct, skill_id, tx, "key-replay-1")
    assert first.status_code == 200
    task_id = first.get_json()["result"]["id"]

    second = _send_keyed(client, acct, skill_id, tx, "key-replay-1")
    assert second.status_code == 200
    assert second.get_json()["result"]["id"] == task_id
    # Consumed exactly once.
    payment = binding.get_payment(tx, CHAIN_ID)
    assert payment["task_id"] == task_id
    assert payment["state"] in (
        binding.STATE_CONSUMED, binding.STATE_SETTLED)


def test_idempotency_key_inflight_and_conflict(
        client, monkeypatch, binding_db, idem_store):
    from sincor2.a2a_idempotency import request_fingerprint

    monkeypatch.setenv("FLASK_ENV", "production")
    # Base44 fix #1 migration: production path = no simulated opt-in
    # (conftest arms PAYMENT_VERIFY_SIMULATED=1 for the harness).
    monkeypatch.delenv("PAYMENT_VERIFY_SIMULATED", raising=False)
    acct = Account.create()
    skill_id = "compliance-sbom"
    tx = _tx()
    fp = request_fingerprint("a2a.send", {
        "skill_id": skill_id,
        "tx_hash": binding.normalize_tx_hash(tx),
        "quote_id": None,
        "input": "Run the job",
    })
    outcome, _ = idem_store.begin("key-inflight-1", "a2a.send", fp)
    assert outcome == "fresh"
    resp = _send_keyed(client, acct, skill_id, tx, "key-inflight-1")
    assert resp.get_json()["error"]["data"]["error"] == "in_flight"
    idem_store.discard("key-inflight-1")

    outcome, _ = idem_store.begin("key-conflict-1", "a2a.send", "other-fp")
    assert outcome == "fresh"
    idem_store.complete("key-conflict-1", 200, {"ok": True})
    resp = _send_keyed(client, acct, skill_id, tx, "key-conflict-1")
    assert resp.status_code == 422
    assert resp.get_json()["error"]["data"]["error"] == \
        "idempotency_conflict"


def test_enqueue_failure_moves_payment_to_credit_due(
        client, monkeypatch, binding_db):
    from sincor2 import task_queue

    def _boom(*a, **k):
        raise task_queue.QueueEnqueueError("broker down", retry_after=5)

    monkeypatch.setenv("FLASK_ENV", "production")
    # Base44 fix #1 migration: production path = no simulated opt-in
    # (conftest arms PAYMENT_VERIFY_SIMULATED=1 for the harness).
    monkeypatch.delenv("PAYMENT_VERIFY_SIMULATED", raising=False)
    monkeypatch.setattr(task_queue, "enqueue", _boom)
    acct = Account.create()
    skill_id = "compliance-sbom"
    price = ai._price_engine.get_price(skill_id)
    tx = _tx()
    _stub_chain(monkeypatch, {tx: _details(acct.address, price)})

    resp = _send(client, acct, skill_id, tx)
    assert resp.get_json()["error"]["code"] == -32012
    payment = binding.get_payment(tx, CHAIN_ID)
    assert payment["state"] == binding.STATE_CREDIT_DUE
    credit = binding.get_credit_for_tx(tx, CHAIN_ID)
    assert credit is not None
    assert credit["state"] == "credit_due"
    assert credit["reason"] == "enqueue_failed"

    # The credited hash can never be re-spent directly on another skill.
    replay = _send(client, acct, "content-blog", tx)
    assert replay.status_code == 409
    assert replay.get_json()["error"]["data"]["error"] == "credit_due"


def test_finalize_failure_moves_payment_to_credit_due(
        binding_db, monkeypatch):
    monkeypatch.setenv("FLASK_ENV", "production")
    # Base44 fix #1 migration: production path = no simulated opt-in
    # (conftest arms PAYMENT_VERIFY_SIMULATED=1 for the harness).
    monkeypatch.delenv("PAYMENT_VERIFY_SIMULATED", raising=False)
    acct = Account.create()
    skill_id = "compliance-sbom"
    price = ai._price_engine.get_price(skill_id)
    tx = _tx()
    binding.reserve_payment(
        tx_hash=tx, chain_id=CHAIN_ID, skill_id=skill_id,
        caller_wallet=acct.address, amount_wei=price,
        payload_digest=binding.payload_digest_for(
            skill_id, acct.address, "Run the job"))
    task = ai._new_task(skill_id, "Run the job", "binding-test",
                        session_id="", axm_paid=price, tx_hash=tx,
                        owner_wallet=acct.address)
    binding.attach_task(tx, CHAIN_ID, task.id)

    ai._finalize_a2a_task(task, None, "executor exploded")

    payment = binding.get_payment(tx, CHAIN_ID)
    assert payment["state"] == binding.STATE_CREDIT_DUE
    credit = binding.get_credit_for_tx(tx, CHAIN_ID)
    assert credit is not None
    assert credit["reason"] == "execution_failed"
    assert credit["task_id"] == task.id

    with pytest.raises(binding.PaymentBindingError) as ei:
        binding.reserve_payment(
            tx_hash=tx, chain_id=CHAIN_ID, skill_id="content-blog",
            caller_wallet=acct.address, amount_wei=price,
            payload_digest="other")
    assert ei.value.kind == "credit_due"


def test_credit_due_never_overrides_settled(binding_db):
    tx = _tx()
    binding.reserve_payment(
        tx_hash=tx, chain_id=CHAIN_ID, skill_id="skill-a",
        caller_wallet="0x" + "aa" * 20, amount_wei=100,
        payload_digest="d")
    assert binding.mark_settled(tx, CHAIN_ID)["state"] == \
        binding.STATE_SETTLED
    assert binding.mark_credit_due(tx, CHAIN_ID, reason="late") is None
    assert binding.get_payment(tx, CHAIN_ID)["state"] == \
        binding.STATE_SETTLED
    assert binding.get_credit_for_tx(tx, CHAIN_ID) is None

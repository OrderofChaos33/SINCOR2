"""P04 — dual-pool re-auction fee rule (offchain marketplace path).

The rule under test (SKU unblock report 2026-11-28, section 4.1):

  * When a task that has been re-auctioned (operator relist,
    ``relist_count >= 1``) settles on the offchain marketplace, a
    re-auction fee of REAUCTION_FEE_BPS (1000 = 10% of the settled task
    value, the researched P04 price — UNRATIFIED) books to treasury as a
    PENDING obligation in the same ConversionLedger the fee-event
    listener and the settle-fee bridge write to.
  * The rule sits behind a DEFAULT-OFF flag
    (``SINCOR_REAUCTION_FEE_ENABLED``): flag off => no fee, ever, and
    ratification is a one-line/config change, not a code change.
  * No fee on a first auction (``relist_count == 0``).
  * Idempotent per task id (the W-227 dedupe lesson): re-booking the
    same re-auction settlement resolves to the same obligation id and
    writes nothing new. Amounts exact in wei.

Accrual only: obligations are pending ledger entries; the conversion
executor stays disarmed and no funds move. The onchain half of P04
(SincorTaskEscrow.reauctionTask) is covered by
tests/pytest/test_p04_reauction_fee.py.
"""
from __future__ import annotations

import os
import shutil
import tempfile

import pytest
from eth_account import Account
from eth_account.messages import encode_defunct

from sincor2 import kya_registry as kya
from sincor2.a2a_inbound import _now_ms, get_fabric, reset_fabric
from sincor2.a2a_identity import register_message as _new_registration_message
from sincor2.a2a_inbound_ext import register_agent_record
from sincor2.a2a_inbound_market import submit_proof
from sincor2.onchain.fee_conversion_executor import ConversionLedger
from sincor2.reauction_fee import (
    REAUCTION_FEE_BPS,
    book_reauction_fee,
    reauction_fee_enabled,
    reauction_fee_wei,
)


# Audit fix 3d migration: legit settlements bind their deliverable
# so the deterministic verification gate passes.
_BOUND_PROOF = {
    "deliverable": {"work_product": "completed deliverable"},
    "deliverable_uri": "https://example.com/deliverable",
}


def _bound_proof(task_id, key):
    """_BOUND_PROOF plus the winner's task-bound content signature
    (mandatory at settlement since the 2026-12-27 accountability
    order)."""
    from eth_account.messages import encode_defunct

    from sincor2.dispute_evidence import (
        content_binding_message, hash_deliverable)
    deliverable = _BOUND_PROOF["deliverable"]
    message = content_binding_message(
        task_id, hash_deliverable(deliverable))
    sig = key.sign_message(encode_defunct(text=message)).signature
    return {**_BOUND_PROOF,
            "content_binding_sig": "0x" + bytes(sig).hex()}


@pytest.fixture(autouse=True)
def _isolated_state(monkeypatch, tmp_path):
    """Hermetic KYA + fabric + fee-ledger state per test."""
    kya_dir = tempfile.mkdtemp(prefix="reauction_kya_")
    store_fd, store_path = tempfile.mkstemp(prefix="reauction_kya_",
                                            suffix=".json")
    os.close(store_fd)
    if os.path.exists(store_path):
        os.unlink(store_path)
    monkeypatch.setenv("KYA_STORE_PATH", store_path)
    monkeypatch.setenv("SINCOR_DATA_DIR", kya_dir)
    monkeypatch.delenv("SINCOR_REAUCTION_FEE_ENABLED", raising=False)
    ledger_path = str(tmp_path / "fee_conversion_ledger.json")
    monkeypatch.setenv("SINCOR_FEE_LEDGER_PATH", ledger_path)
    kya.reset()
    reset_fabric()
    yield ledger_path
    kya.reset()
    reset_fabric()
    if os.path.exists(store_path):
        os.unlink(store_path)
    shutil.rmtree(kya_dir, ignore_errors=True)


def _obligations(ledger_path: str):
    ledger = ConversionLedger(ledger_path)
    return list(ledger._obligations.values())


def _register(agent_id: str, key):
    body = {
        "agent_id": agent_id,
        "name": agent_id,
        "description": "re-auction fee probe agent",
        "version": "0.1.0",
        "capability_tags": ["lead-enrichment"],
        "skills": [{"id": "lead-enrichment", "name": "Lead Enrichment"}],
        "rpc_callback": "https://probe.example/rpc",
        "wallet": key.address,
        "chain_id": 8453,
    }
    ts = _now_ms()
    message = _new_registration_message(agent_id, ts)
    sig = key.sign_message(encode_defunct(text=message)).signature
    body["registration_wallet"] = key.address
    body["registration_ts"] = ts
    body["registration_signature"] = "0x" + bytes(sig).hex()
    return register_agent_record(body)


def _assigned_task(task_id: str, agent_id: str, bounty: float = 1.0,
                   relist_count: int = 0):
    fabric = get_fabric()
    fabric.tasks[task_id] = {
        "task_id": task_id,
        "state": "assigned",
        "assigned_to": agent_id,
        "assigned_at": _now_ms() - 1_000,
        "time_est_ms": 60_000,
        "tags": ["lead-enrichment"],
        "poster_id": "poster-1",
        "winning_bid_axm": bounty,
        "bounty_axm": bounty,
        "relist_count": relist_count,
    }
    return task_id


# --- the flag ---------------------------------------------------------------

def test_flag_defaults_off():
    assert reauction_fee_enabled() is False
    assert REAUCTION_FEE_BPS == 1000


def test_flag_off_books_nothing_even_for_relisted_task(_isolated_state):
    ledger_path = _isolated_state
    out = book_reauction_fee(task_id="task-r1", amount_axm=2.0,
                             relist_count=3, agent_id="agent-x")
    assert out is None
    assert _obligations(ledger_path) == []


# --- the booking rule ---------------------------------------------------------

def test_flag_on_first_auction_books_nothing(_isolated_state, monkeypatch):
    monkeypatch.setenv("SINCOR_REAUCTION_FEE_ENABLED", "1")
    ledger_path = _isolated_state
    out = book_reauction_fee(task_id="task-first", amount_axm=2.0,
                             relist_count=0, agent_id="agent-x")
    assert out is None
    assert _obligations(ledger_path) == []


def test_flag_on_reauction_books_exactly_ten_percent(_isolated_state,
                                                     monkeypatch):
    monkeypatch.setenv("SINCOR_REAUCTION_FEE_ENABLED", "1")
    ledger_path = _isolated_state
    ob = book_reauction_fee(task_id="task-r2", amount_axm=2.0,
                            relist_count=1, agent_id="agent-x",
                            poster_id="poster-1")
    assert ob is not None
    obs = _obligations(ledger_path)
    assert len(obs) == 1
    ob = obs[0]
    # 1000 bps of 2.0 AXM = 0.2 AXM, in wei (ledger stores amount as str).
    assert ob["amount_wei"] == "200000000000000000"
    assert ob["token_in"] == "AXM"
    assert ob["status"] == "pending"
    assert ob["source"]["task_id"] == "task-r2"
    assert ob["source"]["fee_bps"] == 1000
    assert ob["source"]["bridge"] == "reauction_fee"
    assert ob["source"]["relist_count"] == 1


def test_booking_is_idempotent_per_task(_isolated_state, monkeypatch):
    monkeypatch.setenv("SINCOR_REAUCTION_FEE_ENABLED", "1")
    ledger_path = _isolated_state
    first = book_reauction_fee(task_id="task-dup", amount_axm=1.0,
                               relist_count=2, agent_id="agent-x")
    second = book_reauction_fee(task_id="task-dup", amount_axm=1.0,
                                relist_count=2, agent_id="agent-x")
    assert first is not None and second is not None
    assert first["id"] == second["id"]
    obs = _obligations(ledger_path)
    assert len(obs) == 1
    assert obs[0]["amount_wei"] == "100000000000000000"  # 10% of 1.0 AXM


def test_exact_wei_math_and_dust(_isolated_state, monkeypatch):
    monkeypatch.setenv("SINCOR_REAUCTION_FEE_ENABLED", "1")
    assert reauction_fee_wei(0.75) == 75_000_000_000_000_000
    assert reauction_fee_wei(2.0) == 200_000_000_000_000_000
    assert reauction_fee_wei(0.0) == 0
    # 1 wei of value floors to a 0-wei fee: nothing books.
    assert book_reauction_fee(task_id="task-dust",
                              amount_axm=1e-18, relist_count=1,
                              agent_id="agent-x") is None
    assert _obligations(_isolated_state) == []


# --- wiring: the settlement completion sites ---------------------------------

def test_settlement_of_relisted_task_books_fee(_isolated_state, monkeypatch):
    monkeypatch.setenv("SINCOR_REAUCTION_FEE_ENABLED", "1")
    ledger_path = _isolated_state
    key = Account.create()
    _register("reauction-agent-1", key)
    _assigned_task("task-relisted-1", "reauction-agent-1", bounty=2.0,
                   relist_count=1)

    result = submit_proof("task-relisted-1", "reauction-agent-1",
                          "0x" + "ab" * 16,
                          **_bound_proof("task-relisted-1", key))
    assert result is not None
    assert get_fabric().tasks["task-relisted-1"]["state"] == "settled"

    obs = [o for o in _obligations(ledger_path)
           if o["source"].get("bridge") == "reauction_fee"]
    assert len(obs) == 1
    assert obs[0]["amount_wei"] == "200000000000000000"
    assert obs[0]["source"]["task_id"] == "task-relisted-1"


def test_settlement_of_relisted_task_flag_off_books_nothing(_isolated_state):
    ledger_path = _isolated_state
    key = Account.create()
    _register("reauction-agent-2", key)
    _assigned_task("task-relisted-2", "reauction-agent-2", bounty=2.0,
                   relist_count=1)

    result = submit_proof("task-relisted-2", "reauction-agent-2",
                          "0x" + "cd" * 16,
                          **_bound_proof("task-relisted-2", key))
    assert result is not None
    assert get_fabric().tasks["task-relisted-2"]["state"] == "settled"
    # Scoped to the re-auction namespace: the settle-fee bridge (PR #756)
    # legitimately books its own 500 bps obligation for this settlement.
    assert [o for o in _obligations(ledger_path)
            if o["source"].get("bridge") == "reauction_fee"] == []


def test_settlement_of_first_auction_task_books_nothing(_isolated_state,
                                                        monkeypatch):
    monkeypatch.setenv("SINCOR_REAUCTION_FEE_ENABLED", "1")
    ledger_path = _isolated_state
    key = Account.create()
    _register("reauction-agent-3", key)
    _assigned_task("task-first-1", "reauction-agent-3", bounty=2.0,
                   relist_count=0)

    result = submit_proof("task-first-1", "reauction-agent-3",
                          "0x" + "ef" * 16,
                          **_bound_proof("task-first-1", key))
    assert result is not None
    assert get_fabric().tasks["task-first-1"]["state"] == "settled"
    # Scoped to the re-auction namespace: the settle-fee bridge (PR #756)
    # legitimately books its own 500 bps obligation for this settlement.
    assert [o for o in _obligations(ledger_path)
            if o["source"].get("bridge") == "reauction_fee"] == []

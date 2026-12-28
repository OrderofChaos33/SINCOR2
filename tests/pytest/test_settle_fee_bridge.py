"""Settle -> fee bridge: every completed marketplace settlement books the
500 bps platform fee as a pending obligation in the SAME ConversionLedger
the onchain fee-event listener writes to.

The leak (verified 2026-11-07): the marketplace settles on the internal
offchain AXM ledger — no onchain Transfer ever fires — while the fee
listener only watches onchain AXM transfers into the treasury. Settlement
volume therefore produced ZERO fee obligations: the settle plane and the
fee plane were disconnected.

The bridge (sincor2.settle_fee_bridge) closes it at the settlement
completion sites in a2a_inbound_market (submit_proof + sybil-hold
release). Obligations are ACCRUAL ONLY: pending entries in the ledger;
the conversion executor stays DISARMED and no funds move.

Idempotency is the W-227 lesson: the obligation id derives
deterministically from the task id + fee amount, so a duplicate settle
event (retry, hold-release race, re-run) can never double-book.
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
from sincor2.settle_fee_bridge import book_settlement_fee


@pytest.fixture(autouse=True)
def _isolated_state(monkeypatch, tmp_path):
    """Hermetic KYA + fabric + fee-ledger state per test."""
    kya_dir = tempfile.mkdtemp(prefix="feebridge_kya_")
    store_fd, store_path = tempfile.mkstemp(prefix="feebridge_kya_",
                                            suffix=".json")
    os.close(store_fd)
    if os.path.exists(store_path):
        os.unlink(store_path)
    monkeypatch.setenv("KYA_STORE_PATH", store_path)
    monkeypatch.setenv("SINCOR_DATA_DIR", kya_dir)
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


def _register(agent_id: str, key):
    body = {
        "agent_id": agent_id,
        "name": agent_id,
        "description": "fee bridge probe agent",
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


def _assigned_task(task_id: str, agent_id: str, bounty: float = 1.0):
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
    }
    return task_id


def _obligations(ledger_path: str):
    ledger = ConversionLedger(ledger_path)
    return list(ledger._obligations.values())


def test_settlement_books_exactly_one_fee_obligation(_isolated_state):
    """A completed settlement books exactly one 500 bps obligation."""
    ledger_path = _isolated_state
    key = Account.create()
    _register("fee-agent-1", key)
    _assigned_task("task-fee-1", "fee-agent-1", bounty=2.0)

    # Settlement accountability (2026-12-27): the winner's task-bound
    # content signature is mandatory at settlement.
    from sincor2.dispute_evidence import (
        content_binding_message, hash_deliverable)
    _deliverable = {"work_product": "done"}
    _sig = key.sign_message(encode_defunct(text=(
        content_binding_message("task-fee-1", hash_deliverable(_deliverable))
    ))).signature
    result = submit_proof("task-fee-1", "fee-agent-1", "0x" + "ab" * 16,
                      deliverable=_deliverable,
                      deliverable_uri="https://example.com/deliverable",
                      content_binding_sig="0x" + bytes(_sig).hex())
    assert result is not None
    assert get_fabric().tasks["task-fee-1"]["state"] == "settled"

    obs = _obligations(ledger_path)
    assert len(obs) == 1
    ob = obs[0]
    # 500 bps of 2.0 AXM = 0.1 AXM, in wei (ledger stores amount as str).
    assert ob["amount_wei"] == "100000000000000000"
    assert ob["token_in"] == "AXM"
    assert ob["status"] == "pending"
    assert ob["source"]["task_id"] == "task-fee-1"
    assert ob["source"]["fee_bps"] == 500
    assert ob["source"]["bridge"] == "settle_fee_bridge"


def test_duplicate_settle_event_never_double_books(_isolated_state):
    """Re-booking the same settlement (retry / re-run / duplicate event)
    leaves exactly one obligation — the W-227 dedupe lesson."""
    ledger_path = _isolated_state
    first = book_settlement_fee(task_id="task-dup-1", amount_axm=1.0,
                                agent_id="agent-x")
    second = book_settlement_fee(task_id="task-dup-1", amount_axm=1.0,
                                 agent_id="agent-x")
    assert first is not None and second is not None
    assert first["id"] == second["id"]
    obs = _obligations(ledger_path)
    assert len(obs) == 1
    assert obs[0]["amount_wei"] == "50000000000000000"  # 5% of 1.0 AXM


def test_distinct_tasks_same_amount_book_separately(_isolated_state):
    """Two settlements with identical bounties are two obligations —
    the id key is the task, not the amount."""
    ledger_path = _isolated_state
    book_settlement_fee(task_id="task-a", amount_axm=1.0, agent_id="agent-x")
    book_settlement_fee(task_id="task-b", amount_axm=1.0, agent_id="agent-y")
    obs = _obligations(ledger_path)
    assert len(obs) == 2
    assert {ob["source"]["task_id"] for ob in obs} == {"task-a", "task-b"}


def test_zero_and_dust_amounts_book_nothing(_isolated_state):
    ledger_path = _isolated_state
    assert book_settlement_fee(task_id="task-zero", amount_axm=0.0,
                               agent_id="agent-x") is None
    assert book_settlement_fee(task_id="task-neg", amount_axm=-1.0,
                               agent_id="agent-x") is None
    assert _obligations(ledger_path) == []

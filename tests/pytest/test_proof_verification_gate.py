"""Audit fix 3d (2026-11-29) — the proof/payout verification gate.

Founder acceptance checklist covered here:
- A properly formatted dummy hash submitted as a bare receipt does NOT
  stage a payout: the proof is held for adjudicator sign-off.
- Releasing the verification hold settles and writes the
  ``adjudicator_signoff`` verification record.
- A content-bound proof verifies deterministically (record written
  BEFORE staging) and settles.
- ContractNetEvaluator.complete_task emits a ``legacy_state_check``
  record before staging.

Superseded in part by the settlement deliverable gate (Court order,
2026-12-27): the activity engine binding its own settlement record as
the deliverable NO LONGER settles — internal bookkeeping is not a
deliverable.  See test_settlement_deliverable_gate.py.
"""

import os
import shutil
import tempfile

import pytest
from eth_account import Account
from eth_account.messages import encode_defunct

from sincor2 import kya_registry as kya
from sincor2 import proof_verification as pv
from sincor2.a2a_inbound import _now_ms, get_fabric, reset_fabric
from sincor2.a2a_identity import register_message as _new_registration_message
from sincor2.a2a_inbound_ext import register_agent_record
from sincor2.a2a_inbound_market import _release_sybil_hold, submit_proof

DUMMY_HASH = "0x" + "ab" * 32


@pytest.fixture(autouse=True)
def _isolated_state(monkeypatch, tmp_path):
    kya_dir = tempfile.mkdtemp(prefix="proofgate_kya_")
    store_fd, store_path = tempfile.mkstemp(
        prefix="proofgate_kya_", suffix=".json")
    os.close(store_fd)
    if os.path.exists(store_path):
        os.unlink(store_path)
    monkeypatch.setenv("KYA_STORE_PATH", store_path)
    monkeypatch.setenv("SINCOR_DATA_DIR", kya_dir)
    monkeypatch.setenv(
        "SINCOR_PROOF_VERIFICATION_DB_PATH",
        str(tmp_path / "proof_verifications.db"))
    kya.reset()
    reset_fabric()
    yield
    kya.reset()
    reset_fabric()
    if os.path.exists(store_path):
        os.unlink(store_path)
    shutil.rmtree(kya_dir, ignore_errors=True)


def _register(agent_id: str, key):
    body = {
        "agent_id": agent_id,
        "name": agent_id,
        "description": "proof gate probe agent",
        "version": "0.1.0",
        "capability_tags": ["lead-enrichment"],
        "skills": [{"id": "lead-enrichment", "name": "Lead Enrichment"}],
        "rpc_callback": "https://probe.example/rpc",
        "wallet": key.address,
        "chain_id": 8453,
        "registration_wallet": key.address,
    }
    ts = _now_ms()
    message = _new_registration_message(agent_id, ts)
    sig = key.sign_message(encode_defunct(text=message)).signature
    body["registration_ts"] = ts
    body["registration_signature"] = "0x" + bytes(sig).hex()
    return register_agent_record(body)


def _assigned_task(task_id: str, agent_id: str, poster_id: str):
    fabric = get_fabric()
    fabric.tasks[task_id] = {
        "task_id": task_id,
        "state": "assigned",
        "assigned_to": agent_id,
        "assigned_at": _now_ms() - 1_000,
        "time_est_ms": 60_000,
        "tags": ["lead-enrichment"],
        "poster_id": poster_id,
        "winning_bid_axm": 1.0,
        "bounty_axm": 1.0,
    }
    return task_id


_WORKER_KEYS = {}


def _setup(task_id="task-gate-1"):
    poster_key, worker_key = Account.create(), Account.create()
    _register("gate-poster", poster_key)
    _register("gate-worker", worker_key)
    _WORKER_KEYS["gate-worker"] = worker_key
    _assigned_task(task_id, "gate-worker", "gate-poster")
    return task_id


def _bound_sig(task_id, content):
    """Task-bound content signature by the gate-worker's key
    (mandatory at settlement since the 2026-12-27 accountability
    order)."""
    from sincor2.dispute_evidence import (
        content_binding_message, hash_deliverable)
    key = _WORKER_KEYS["gate-worker"]
    message = content_binding_message(task_id, hash_deliverable(content))
    sig = key.sign_message(encode_defunct(text=message)).signature
    return "0x" + bytes(sig).hex()


def test_dummy_hash_bare_receipt_is_held_no_payout():
    task_id = _setup()
    proof = submit_proof(task_id, "gate-worker", DUMMY_HASH)
    assert proof["status"] == "held"
    assert proof["payout"] is None
    assert proof["verification"]["status"] == "pending"
    fabric = get_fabric()
    task = fabric.tasks[task_id]
    assert task["state"] == "held"
    assert task["sybil_hold"]["kind"] == "proof_verification"
    assert task["sybil_hold"]["reason"] == "proof_verification_required"
    # Nothing staged, nothing verified yet.
    assert "payout_staged_digest" not in task
    assert pv.get_verification(task_id) is None


def test_verification_hold_release_settles_with_signoff():
    task_id = _setup()
    submit_proof(task_id, "gate-worker", DUMMY_HASH)
    snap = _release_sybil_hold(task_id, decided_by="gate-test-admin")
    assert snap["payout"] is not None
    assert snap["payout"]["ok"] is True
    fabric = get_fabric()
    assert fabric.tasks[task_id]["state"] == "settled"
    record = pv.get_verification(task_id)
    assert record is not None
    assert record["method"] == pv.METHOD_ADJUDICATOR_SIGNOFF
    assert record["passed"] is True
    assert record["details"]["decided_by"] == "gate-test-admin"


def test_bound_proof_settles_with_deterministic_record():
    task_id = _setup()
    _content = {"report": "lead enrichment complete", "rows": 42}
    proof = submit_proof(
        task_id, "gate-worker", DUMMY_HASH,
        deliverable=_content,
        deliverable_uri="https://example.com/deliverables/1",
        content_binding_sig=_bound_sig(task_id, _content))
    assert proof["payout"] is not None
    assert proof["payout"]["ok"] is True
    assert proof["content_bound"] is True
    assert proof["verification"]["method"] == \
        pv.METHOD_DETERMINISTIC_EVIDENCE
    assert "deliverable_hash_recomputed" in proof["verification"]["checks"]
    fabric = get_fabric()
    assert fabric.tasks[task_id]["state"] == "settled"
    record = pv.get_verification(task_id)
    assert record is not None
    assert record["method"] == pv.METHOD_DETERMINISTIC_EVIDENCE
    assert record["passed"] is True


def test_activity_engine_settle_binds_its_record():
    """Settlement accountability (2026-12-27, second half of Court's
    order): the engine's design premise — its deliverable IS its
    settlement record — is removed outright.  The engine no longer
    calls submit_proof at all: _settle records a mandate refusal and
    the task does NOT settle.  (Before the deliverable gate this
    asserted the record bound, verified, and settled — the exact
    mechanism behind the 4,573 artifact-less settlements in the
    2026-12-27 audit; the gate then refused the record at
    submit_proof; the mandate fix removes the attempt itself.)"""
    from sincor2 import activity_engine

    task_id = _setup("task-engine-1")
    task = {"task_id": task_id, "assigned_to": "gate-worker"}
    rec = {"task_key": "engine-key-1"}
    outcome = activity_engine._settle(task, rec)
    assert outcome == "settlement-refused: engine mandate"
    assert rec["settlement"]["mode"] == "refused-by-mandate"
    fabric = get_fabric()
    assert fabric.tasks[task_id]["state"] == "assigned"
    assert pv.get_verification(task_id) is None


def test_contract_net_complete_task_emits_legacy_record(tmp_path,
                                                        monkeypatch):
    from sincor2.contract_net import (
        ContractNetEvaluator, MemoryHashStore)

    monkeypatch.setenv(
        "SINCOR_PROOF_VERIFICATION_DB_PATH",
        str(tmp_path / "proof_verifications.db"))
    store = MemoryHashStore()
    store.hset("task:task-cn-1:meta", mapping={
        "status": "assigned",
        "assigned_agent": "cn-agent",
        "winning_bid_axm": "2.5",
    })
    evaluator = ContractNetEvaluator(store)
    receipt = evaluator.complete_task(
        "task-cn-1", "0x" + "cd" * 32, "0x" + "11" * 20)
    assert receipt["ok"] is True
    assert receipt["verification"]["method"] == \
        pv.METHOD_LEGACY_STATE_CHECK
    record = pv.get_verification("task-cn-1")
    assert record is not None
    assert record["method"] == pv.METHOD_LEGACY_STATE_CHECK
    assert "artifact_hash_computed" in record["checks"]
    # A malformed receipt never stages and writes no passing record.
    store.hset("task:task-cn-2:meta", mapping={
        "status": "assigned",
        "assigned_agent": "cn-agent",
        "winning_bid_axm": "2.5",
    })
    bad = evaluator.complete_task("task-cn-2", "not-a-hash",
                                  "0x" + "11" * 20)
    assert bad["ok"] is False
    assert pv.get_verification("task-cn-2") is None

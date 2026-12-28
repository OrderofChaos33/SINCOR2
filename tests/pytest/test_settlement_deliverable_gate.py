"""Settlement deliverable gate (Court order, 2026-12-27).

The settlement-work audit of 2026-12-27 found that all 4,573 board
settlements bound their deliverable hash to the activity engine's own
settlement bookkeeping record, and that deliverable content was never
persisted anywhere.  The gate now enforced in ``submit_proof``:

- settlement is refused when the deliverable content is missing
  (pre-built evidence whose hash has nothing in the deliverable
  store);
- settlement is refused when the stored content's hash does not
  recompute to the recorded deliverable hash;
- settlement is refused when the "deliverable" is an internal
  bookkeeping record (the activity engine's settlement record);
- a legitimate settlement with a real, persisted deliverable still
  succeeds, and the content is retrievable from the store under the
  hash recorded on the task.
"""

import os
import shutil
import tempfile
from pathlib import Path

import pytest
from eth_account import Account
from eth_account.messages import encode_defunct

from sincor2 import deliverable_store as ds
from sincor2 import kya_registry as kya
from sincor2 import proof_verification as pv
from sincor2.a2a_identity import register_message as _new_registration_message
from sincor2.a2a_inbound import _now_ms, get_fabric, reset_fabric
from sincor2.a2a_inbound_ext import register_agent_record
from sincor2.a2a_inbound_market import submit_proof
from sincor2.dispute_evidence import (
    build_evidence, content_binding_message, hash_deliverable)

RECEIPT = "0x" + "ab" * 32
REAL_WORK = {"report": "lead enrichment complete", "rows": 42}
SETTLEMENT_RECORD = {
    "kind": "activity-engine-settlement",
    "task_key": "some-task-key",
    "task_id": "task-gate-x",
    "winner": "gate-worker",
    "receipt_preimage": "activity-engine|settlement|some-task-key|"
                        "gate-worker|1798409970109",
    "mode": "gasless-ledger-only",
}


@pytest.fixture(autouse=True)
def _isolated_state(monkeypatch, tmp_path):
    kya_dir = tempfile.mkdtemp(prefix="delivgate_kya_")
    store_fd, store_path = tempfile.mkstemp(
        prefix="delivgate_kya_", suffix=".json")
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
        "description": "deliverable gate probe agent",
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


_WORKER_KEYS = {}


def _bound_sig(task_id, content=REAL_WORK):
    """Task-bound content signature by the gate-worker's key
    (mandatory at settlement since the 2026-12-27 accountability
    order: the winner signs deliverable hash + task id)."""
    key = _WORKER_KEYS["gate-worker"]
    message = content_binding_message(task_id, hash_deliverable(content))
    sig = key.sign_message(encode_defunct(text=message)).signature
    return "0x" + bytes(sig).hex()


def _setup(task_id="task-deliv-1"):
    _register("gate-poster", Account.create())
    _WORKER_KEYS["gate-worker"] = Account.create()
    _register("gate-worker", _WORKER_KEYS["gate-worker"])
    fabric = get_fabric()
    fabric.tasks[task_id] = {
        "task_id": task_id,
        "state": "assigned",
        "assigned_to": "gate-worker",
        "assigned_at": _now_ms() - 1_000,
        "time_est_ms": 60_000,
        "tags": ["lead-enrichment"],
        "poster_id": "gate-poster",
        "winning_bid_axm": 1.0,
        "bounty_axm": 1.0,
    }
    return task_id


def _evidence_for(content, receipt=RECEIPT):
    ev = build_evidence(receipt, content,
                        "https://example.com/deliverables/1")
    return {
        "payment_receipt_hash": ev.payment_receipt_hash,
        "deliverable_hash": ev.deliverable_hash,
        "deliverable_uri": ev.deliverable_uri,
        "content_binding_sig": ev.content_binding_sig,
    }


def test_bookkeeping_record_is_not_a_deliverable():
    task_id = _setup()
    with pytest.raises(ValueError, match="bookkeeping"):
        submit_proof(task_id, "gate-worker", RECEIPT,
                     deliverable=SETTLEMENT_RECORD,
                     deliverable_uri="https://getsincor.com/api/a2a/"
                                     "tasks/task-gate-x")
    fabric = get_fabric()
    assert fabric.tasks[task_id]["state"] == "assigned"
    assert pv.get_verification(task_id) is None


def test_missing_deliverable_content_is_refused():
    """Pre-built evidence whose hash has nothing persisted behind it
    must not settle: a hash alone is not a deliverable."""
    task_id = _setup()
    evidence = _evidence_for(REAL_WORK)
    with pytest.raises(ValueError, match="not persisted"):
        submit_proof(task_id, "gate-worker", RECEIPT, evidence=evidence)
    fabric = get_fabric()
    assert fabric.tasks[task_id]["state"] == "assigned"
    assert pv.get_verification(task_id) is None


def test_stored_content_hash_mismatch_is_refused():
    """Content persisted, then tampered with in the store: the stored
    bytes no longer recompute to the recorded hash, so settlement is
    refused."""
    task_id = _setup()
    deliverable_hash = ds.persist_deliverable(REAL_WORK)
    path = Path(os.environ["SINCOR_DATA_DIR"]) / "deliverables" / (
        deliverable_hash[2:] + ".bin")
    assert path.exists()
    path.write_bytes(b'{"report":"tampered","rows":0}')
    evidence = _evidence_for(REAL_WORK)
    assert evidence["deliverable_hash"] == deliverable_hash
    with pytest.raises(ValueError, match="mismatch"):
        submit_proof(task_id, "gate-worker", RECEIPT, evidence=evidence)
    fabric = get_fabric()
    assert fabric.tasks[task_id]["state"] == "assigned"


def test_legitimate_deliverable_settles_and_is_retrievable():
    task_id = _setup()
    proof = submit_proof(task_id, "gate-worker", RECEIPT,
                         deliverable=REAL_WORK,
                         deliverable_uri="https://example.com/"
                                         "deliverables/1",
                         content_binding_sig=_bound_sig(task_id))
    assert proof["payout"] is not None
    assert proof["payout"]["ok"] is True
    assert "deliverable_persisted" in proof["verification"]["checks"]
    fabric = get_fabric()
    task = fabric.tasks[task_id]
    assert task["state"] == "settled"
    recorded = task["deliverable_evidence"]["deliverable_hash"]
    assert recorded == hash_deliverable(REAL_WORK)
    stored = ds.fetch_deliverable(recorded)
    assert stored is not None
    assert hash_deliverable(stored) == recorded


def test_evidence_form_settles_when_content_prepersisted():
    task_id = _setup()
    ds.persist_deliverable(REAL_WORK)
    evidence = _evidence_for(REAL_WORK)
    evidence["content_binding_sig"] = _bound_sig(task_id)
    proof = submit_proof(task_id, "gate-worker", RECEIPT,
                         evidence=evidence)
    assert proof["payout"] is not None
    assert proof["payout"]["ok"] is True
    fabric = get_fabric()
    assert fabric.tasks[task_id]["state"] == "settled"

"""Settlement accountability (Court order, 2026-12-27).

Consequences + protocols for the settlement fraud proved by the
2026-12-27 audit (all 4,573 board settlements were the activity
engine's own bookkeeping records):

- a sanctioned agent's settlement is refused (winner or poster);
- a sanctioned agent cannot post a task;
- an unsigned deliverable is refused (content_binding_sig is
  mandatory and task-bound);
- a deliverable signed by the wrong key is refused;
- a negative-score winner cannot settle;
- an activity-engine poster's task cannot settle, and a liveness
  agent cannot win a work task (mandate by agent class);
- the clawback reverses fraud allocations and the pool reconciles;
- a clean, non-sanctioned agent with a real persisted, task-bound
  signed deliverable still settles (and lands in the deep-audit queue
  when the sample is forced to 1-in-1).
"""

import os
import shutil
import tempfile

import pytest
from eth_account import Account
from eth_account.messages import encode_defunct

from sincor2 import agent_sanctions as sanctions
from sincor2 import kya_registry as kya
from sincor2 import settlement_audit as audit_queue
from sincor2.a2a_bounty_pool import BountyPool
from sincor2.a2a_identity import register_message as _new_registration_message
from sincor2.a2a_inbound import _now_ms, get_fabric, reset_fabric
from sincor2.a2a_inbound_ext import register_agent_record
from sincor2.a2a_inbound_market import create_task, submit_proof
from sincor2.dispute_evidence import (
    content_binding_message, hash_deliverable)
from sincor2.settlement_remediation import apply_court_order

RECEIPT = "0x" + "cd" * 32
REAL_WORK = {"report": "lead enrichment complete", "rows": 42}


@pytest.fixture(autouse=True)
def _isolated_state(monkeypatch, tmp_path):
    kya_dir = tempfile.mkdtemp(prefix="acct_kya_")
    store_fd, store_path = tempfile.mkstemp(
        prefix="acct_kya_", suffix=".json")
    os.close(store_fd)
    if os.path.exists(store_path):
        os.unlink(store_path)
    monkeypatch.setenv("KYA_STORE_PATH", store_path)
    monkeypatch.setenv("SINCOR_DATA_DIR", kya_dir)
    monkeypatch.setenv(
        "SINCOR_PROOF_VERIFICATION_DB_PATH",
        str(tmp_path / "proof_verifications.db"))
    monkeypatch.setenv(
        "SINCOR_AGENT_SANCTIONS_PATH", str(tmp_path / "sanctions.json"))
    monkeypatch.setenv(
        "SINCOR_SETTLEMENT_AUDIT_PATH", str(tmp_path / "audit_queue.json"))
    kya.reset()
    reset_fabric()
    sanctions.reset_sanctions()
    audit_queue.reset_audit_queue()
    yield
    kya.reset()
    reset_fabric()
    sanctions.reset_sanctions()
    audit_queue.reset_audit_queue()
    if os.path.exists(store_path):
        os.unlink(store_path)
    shutil.rmtree(kya_dir, ignore_errors=True)


def _register(agent_id: str, key):
    body = {
        "agent_id": agent_id,
        "name": agent_id,
        "description": "accountability probe agent",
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


def _setup(task_id="task-acct-1", *, poster_id="acct-poster",
           winner_id="acct-worker", skill_tags=("lead-enrichment",),
           skill="lead-enrichment", winner_score=None):
    poster_key = Account.create()
    winner_key = Account.create()
    fabric = get_fabric()
    for agent_id, key in ((poster_id, poster_key), (winner_id, winner_key)):
        try:
            _register(agent_id, key)
        except ValueError as err:
            if "reserved agent_id" not in str(err):
                raise
            # Platform-reserved ids (sincor-*, axm-*) are seeded
            # internally in production, never via the public
            # registration API — mirror that here.
            fabric.agents[agent_id] = {
                "agent_id": agent_id, "name": agent_id,
                "wallet": key.address, "reputation": 0.0,
            }
    task = {
        "task_id": task_id,
        "state": "assigned",
        "assigned_to": winner_id,
        "assigned_at": _now_ms() - 1_000,
        "time_est_ms": 60_000,
        "tags": list(skill_tags),
        "skill": skill,
        "poster_id": poster_id,
        "winning_bid_axm": 1.0,
        "bounty_axm": 1.0,
    }
    if winner_score is not None:
        task["winner_score"] = winner_score
    fabric.tasks[task_id] = task
    return task_id, winner_key


def _bound_sig(task_id, key, content=REAL_WORK, signer=None):
    """The task-bound content signature for a deliverable: the winner
    signs content_binding_message(task_id, deliverable_hash)."""
    deliverable_hash = hash_deliverable(content)
    message = content_binding_message(task_id, deliverable_hash)
    sig = (signer or key).sign_message(
        encode_defunct(text=message)).signature
    return "0x" + bytes(sig).hex()


def _submit(task_id, winner_id, key, signer=None, sig_override=None):
    sig = (_bound_sig(task_id, key, signer=signer)
           if sig_override is None else sig_override)
    return submit_proof(
        task_id, winner_id, RECEIPT, deliverable=REAL_WORK,
        deliverable_uri="https://example.com/deliverables/1",
        content_binding_sig=sig)


def test_clean_signed_settlement_still_settles(monkeypatch):
    monkeypatch.setenv("SINCOR_SETTLEMENT_AUDIT_SAMPLE_N", "1")
    task_id, key = _setup()
    result = _submit(task_id, "acct-worker", key)
    assert result["payout"]["ok"] is True
    fabric = get_fabric()
    assert fabric.tasks[task_id]["state"] == "settled"
    checks = result["verification"]["checks"]
    assert "content_binding_sig_verified" in checks
    # 1-in-1 sample: the settlement is in the deep-audit queue.
    snap = audit_queue.queue_snapshot()
    assert snap["count"] == 1
    assert snap["entries"][0]["task_id"] == task_id
    assert snap["entries"][0]["status"] == "pending_review"


def test_sanctioned_winner_settlement_refused():
    task_id, key = _setup()
    sanctions.sanction_agent(
        "acct-worker", reason="test sanction", order_ref="test-order")
    with pytest.raises(PermissionError, match="sanctioned"):
        _submit(task_id, "acct-worker", key)
    assert get_fabric().tasks[task_id]["state"] == "assigned"


def test_sanctioned_poster_settlement_refused():
    task_id, key = _setup()
    sanctions.sanction_agent(
        "acct-poster", reason="test sanction", order_ref="test-order")
    with pytest.raises(PermissionError, match="sanctioned"):
        _submit(task_id, "acct-worker", key)
    assert get_fabric().tasks[task_id]["state"] == "assigned"


def test_sanctioned_poster_cannot_post_task():
    sanctions.sanction_agent(
        "acct-poster", reason="test sanction", order_ref="test-order")
    with pytest.raises(PermissionError, match="sanctioned"):
        create_task("lead-enrichment", 1.0, poster_id="acct-poster")


def test_unsigned_deliverable_refused():
    task_id, key = _setup()
    with pytest.raises(ValueError, match="content_binding_sig"):
        _submit(task_id, "acct-worker", key, sig_override="")
    assert get_fabric().tasks[task_id]["state"] == "assigned"


def test_wrong_signer_deliverable_refused():
    task_id, key = _setup()
    with pytest.raises(ValueError, match="does not match"):
        _submit(task_id, "acct-worker", key, signer=Account.create())
    assert get_fabric().tasks[task_id]["state"] == "assigned"


def test_negative_score_winner_refused():
    task_id, key = _setup(winner_score=-1.2345)
    with pytest.raises(PermissionError, match="negative"):
        _submit(task_id, "acct-worker", key)
    assert get_fabric().tasks[task_id]["state"] == "assigned"


def test_negative_reputation_winner_refused():
    task_id, key = _setup()
    fabric = get_fabric()
    fabric.agents["acct-worker"]["reputation"] = -0.5
    with pytest.raises(PermissionError, match="negative"):
        _submit(task_id, "acct-worker", key)


def test_activity_engine_task_cannot_settle():
    task_id, key = _setup(poster_id="axm-activity-engine-42")
    with pytest.raises(PermissionError, match="activity"):
        _submit(task_id, "acct-worker", key)
    assert get_fabric().tasks[task_id]["state"] == "assigned"


def test_liveness_agent_cannot_win_work_task():
    task_id, key = _setup(winner_id="sincor-liveness-77")
    with pytest.raises(PermissionError, match="liveness"):
        _submit(task_id, "sincor-liveness-77", key)
    assert get_fabric().tasks[task_id]["state"] == "assigned"


def test_liveness_agent_can_settle_liveness_task():
    task_id, key = _setup(
        winner_id="sincor-liveness-78", skill="liveness",
        skill_tags=("liveness",))
    result = _submit(task_id, "sincor-liveness-78", key)
    assert result["payout"]["ok"] is True
    assert get_fabric().tasks[task_id]["state"] == "settled"


def test_sanction_flag_stamped_and_reinstatement():
    _register("acct-flagged", Account.create())
    sanctions.sanction_agent(
        "acct-flagged", reason="test sanction", order_ref="test-order")
    fabric = get_fabric()
    assert sanctions.stamp_fabric_agents(fabric) == 1
    rec = fabric.agents["acct-flagged"]
    assert rec["sanctioned"]["active"] is True
    assert rec["sanctioned"]["order_ref"] == "test-order"
    sanctions.reinstate_agent("acct-flagged", by="court-admin")
    assert sanctions.is_sanctioned("acct-flagged") is False
    assert sanctions.stamp_fabric_agents(fabric) == 0
    assert "sanctioned" not in fabric.agents["acct-flagged"]
    actions = [e["action"] for e in sanctions.snapshot()["events"]]
    assert actions == ["sanction_applied", "sanction_reinstated"]


def test_clawback_reconciles_pool(tmp_path, monkeypatch):
    monkeypatch.setenv("SINCOR_LAUNCH_BOUNTY_AXM", "1000")
    # A fresh pool auto-funds the full configured reserve on boot.
    pool = BountyPool(str(tmp_path / "pool.json"))
    assert pool.summary()["funded_axm"] == 1000.0
    alloc = pool.allocate("task-fraud-1", 2.5, reason="test bounty")
    pool.spend(alloc["allocation_id"])
    before = pool.summary()
    assert before["paid_out_axm"] == 2.5
    assert before["available_axm"] == 997.5

    fabric = get_fabric()
    fabric.tasks["task-fraud-1"] = {
        "task_id": "task-fraud-1",
        "state": "settled",
        "poster_id": "axm-activity-engine-03",
        "assigned_to": "sincor-liveness-02",
        "payout_axm": 1.6075,
        "pool_allocation_id": alloc["allocation_id"],
        "deliverable_evidence": {"content_binding_sig": ""},
    }
    report = apply_court_order(fabric=fabric, pool=pool)

    after = pool.summary()
    assert report["fraud_tasks_matched"] == 1
    assert report["allocations_reversed"] == 1
    assert report["pool_axm_reversed"] == 2.5
    assert report["per_winner"]["sincor-liveness-02"][
        "payout_axm_reversed"] == 1.6075
    assert after["paid_out_axm"] == 0.0
    assert after["available_axm"] == 1000.0
    assert after["settlements_executed"] == 0
    verification = pool.verify_ledger()
    assert verification["ok"] is True, verification
    status = {a["allocation_id"]: a for a in pool.status()["allocations"]}
    assert status[alloc["allocation_id"]]["state"] == "reversed"
    # Original settlement record untouched.
    assert fabric.tasks["task-fraud-1"]["state"] == "settled"
    # Sanctions applied to all 14 court-order identities + events.
    assert sanctions.is_sanctioned("axm-activity-engine-03")
    assert sanctions.is_sanctioned("sincor-liveness-02")
    events = sanctions.snapshot()["events"]
    clawbacks = [e for e in events if e["action"] == "clawback_reversal"]
    assert len(clawbacks) == 1
    assert clawbacks[0]["agent_id"] == "sincor-liveness-02"
    assert clawbacks[0]["amount_axm"] == 1.6075

    # Idempotent: a second run reverses nothing and totals hold.
    report2 = apply_court_order(fabric=fabric, pool=pool)
    assert report2["allocations_reversed"] == 0
    assert pool.summary()["paid_out_axm"] == 0.0
    assert pool.verify_ledger()["ok"] is True

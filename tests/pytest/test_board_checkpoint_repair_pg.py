"""Board durability regressions (2026-12-22 production incident).

Production: ``/data/marketplace_checkpoints.db``'s latest board
checkpoint failed its digest binding ("state digest mismatch") and
``_save_tasks`` aborted every save — nothing on the board was persisted
and every redeploy lost it. Covers:

* the snapshot digest is computed over the exact stored JSON text, so
  values JSON normalizes on round trip (tuples) still verify;
* a failing board checkpoint store is backed up, quarantined and
  repaired (salvage of the newest verified version, else the legacy
  JSON board) without data loss, and saves resume;
* repair refuses (fail-closed preserved) when nothing verified exists;
* a save whose reload still fails persists from memory (degraded mode)
  instead of silently stopping;
* the Postgres backstop round-trips state and verifies its digest
  (integration; opt-in via SINCOR_TEST_PG_URL);
* the synthetic-market stop switch blocks liveness/engine/fountain
  writes and leaves real agents untouched.
"""

from __future__ import annotations

import json
import os
import sqlite3
import tempfile
import uuid

import pytest
from flask import Flask

from sincor2.a2a_inbound import (
    _save_tasks,
    get_fabric,
    reset_fabric,
)
from sincor2.a2a_inbound_market import create_task


@pytest.fixture(autouse=True)
def _isolated_state(monkeypatch):
    import sincor2.a2a_bounty_pool as pool_mod
    from sincor2 import kya_registry as kya

    kya_dir = tempfile.mkdtemp(prefix="repair_kya_")
    monkeypatch.setenv("KYA_STORE_PATH", os.path.join(kya_dir, "kya.json"))
    monkeypatch.setenv("SINCOR_DATA_DIR", kya_dir)
    old_pool = pool_mod._POOL
    pool_mod._POOL = None
    kya.reset()
    reset_fabric()
    yield
    kya.reset()
    reset_fabric()
    pool_mod._POOL = old_pool


@pytest.fixture
def persist_env(tmp_path, monkeypatch):
    env = {
        "tasks": tmp_path / "a2a_tasks.json",
        "checkpoints": tmp_path / "checkpoints.db",
    }
    monkeypatch.setenv("SINCOR_A2A_TASKS_PATH", str(env["tasks"]))
    monkeypatch.setenv("SINCOR_MARKETPLACE_CHECKPOINT_PATH",
                       str(env["checkpoints"]))
    monkeypatch.setenv("SINCOR_BOUNTY_POOL_PATH", str(tmp_path / "pool.json"))
    monkeypatch.setenv("SINCOR_BOARD_CHECKPOINT_AUTOREPAIR", "1")
    monkeypatch.delenv("DATABASE_URL", raising=False)
    import sincor2.a2a_inbound as inbound
    inbound._REPAIR_STATE["attempted"] = False
    return env


def _corrupt_latest_board_checkpoint(db_path):
    """Simulate the production state: the latest 'board' row's stored
    state no longer matches the digest its state_saved event recorded
    (what the pre-fix save code produced when its two serializations
    differed)."""
    conn = sqlite3.connect(str(db_path))
    try:
        row = conn.execute(
            "SELECT version, state FROM ws_checkpoints WHERE run_id = ?"
            " AND name = ? ORDER BY version DESC LIMIT 1",
            ("marketplace-board", "board")).fetchone()
        assert row is not None
        version, state = row
        parsed = json.loads(state)
        for task in parsed.get("tasks") or []:
            task["state"] = "settled"  # any content change breaks the digest
        conn.execute(
            "UPDATE ws_checkpoints SET state = ? WHERE run_id = ?"
            " AND name = ? AND version = ?",
            (json.dumps(parsed, sort_keys=True), "marketplace-board",
             "board", version))
        conn.commit()
    finally:
        conn.close()


def _board_raise(fabric):
    from sincor2.workflow_state import (
        BOARD_CHECKPOINT_NAME, BOARD_RUN_ID, WorkflowStateStore,
        load_state_snapshot_checkpoint,
    )
    from sincor2.a2a_inbound import _board_checkpoint_db_path
    store = WorkflowStateStore.open(str(_board_checkpoint_db_path()))
    try:
        return load_state_snapshot_checkpoint(
            store, BOARD_RUN_ID, BOARD_CHECKPOINT_NAME)
    finally:
        store.close()


# ---------------------------------------------------------------------------
# Digest canonicalization
# ---------------------------------------------------------------------------

def test_snapshot_digest_verifies_after_json_normalization(tmp_path):
    """A tuple in the state serializes to a JSON list; the old code
    digested the in-memory object and re-serialized it separately, so
    the load-time digest over the parsed (list) form never matched.
    The digest must be bound to the exact stored text."""
    from sincor2.workflow_state import (
        WorkflowStateStore, load_state_snapshot_checkpoint,
        save_state_snapshot,
    )
    db = tmp_path / "ws.db"
    store = WorkflowStateStore.open(str(db))
    try:
        state = {"tasks": [{"task_id": "t1", "tags": ("defi", "risk"),
                            "amount": 1.5}], "n": 3}
        save_state_snapshot(store, "run-x", "snap", state)
    finally:
        store.close()
    store = WorkflowStateStore.open(str(db))
    try:
        loaded = load_state_snapshot_checkpoint(store, "run-x", "snap")
        assert loaded is not None
        assert loaded.state["tasks"][0]["tags"] == ["defi", "risk"]
    finally:
        store.close()


def test_snapshot_digest_still_detects_tampering(tmp_path):
    from sincor2.workflow_state import (
        WorkflowStateError, WorkflowStateStore,
        load_state_snapshot_checkpoint, save_state_snapshot,
    )
    db = tmp_path / "ws.db"
    store = WorkflowStateStore.open(str(db))
    try:
        save_state_snapshot(store, "run-y", "snap", {"a": 1})
    finally:
        store.close()
    conn = sqlite3.connect(str(db))
    conn.execute("UPDATE ws_checkpoints SET state = ? WHERE run_id = ?",
                 (json.dumps({"a": 2}), "run-y"))
    conn.commit()
    conn.close()
    store = WorkflowStateStore.open(str(db))
    try:
        with pytest.raises(WorkflowStateError, match="digest mismatch"):
            load_state_snapshot_checkpoint(store, "run-y", "snap")
    finally:
        store.close()


# ---------------------------------------------------------------------------
# Autorepair of the board checkpoint store
# ---------------------------------------------------------------------------

def test_repair_salvages_older_verified_checkpoint(persist_env):
    fabric = get_fabric()
    t1 = create_task("lead-enrichment", bounty_axm=2.0)
    t2 = create_task("lead-enrichment", bounty_axm=3.0)
    assert persist_env["checkpoints"].is_file()
    _corrupt_latest_board_checkpoint(persist_env["checkpoints"])
    # Saves would abort against the corrupt latest checkpoint...
    _save_tasks(fabric)
    # ...until a restart repairs it. An older retained version verifies,
    # so the board survives from the checkpoint (bids included), not
    # just the tasks JSON.
    import sincor2.a2a_inbound as inbound
    inbound._FABRIC = None
    fabric2 = get_fabric()
    assert set(fabric2.tasks) >= {t1["task_id"], t2["task_id"]}
    # Backups exist and the failing store was quarantined, not deleted.
    # The store itself is preserved by the quarantine rename (no copy),
    # and the small JSON side files are copied into board_backups/.
    backups = list((persist_env["checkpoints"].parent / "board_backups")
                   .glob("*/*"))
    assert any(p.name == "a2a_tasks.json" for p in backups)
    assert list(persist_env["checkpoints"].parent.glob(
        "checkpoints.db.corrupt-*"))
    # And saves resume: a new task lands in the fresh checkpoint store.
    t3 = create_task("lead-enrichment", bounty_axm=4.0)
    _save_tasks(fabric2)
    cp = _board_raise(fabric2)
    assert cp is not None and t3["task_id"] in {
        t.get("task_id") for t in cp.state["tasks"]}


def test_repair_from_legacy_json_when_nothing_salvages(persist_env,
                                                      monkeypatch):
    fabric = get_fabric()
    t1 = create_task("lead-enrichment", bounty_axm=2.0)
    _save_tasks(fabric)
    # Corrupt EVERY retained checkpoint version.
    conn = sqlite3.connect(str(persist_env["checkpoints"]))
    for version, state in conn.execute(
            "SELECT version, state FROM ws_checkpoints WHERE name='board'"
    ).fetchall():
        parsed = json.loads(state)
        for task in parsed.get("tasks") or []:
            task["state"] = "settled"
        conn.execute(
            "UPDATE ws_checkpoints SET state=? WHERE name='board'"
            " AND version=?", (json.dumps(parsed), version))
    conn.commit()
    conn.close()
    import sincor2.a2a_inbound as inbound
    inbound._FABRIC = None
    fabric2 = get_fabric()
    assert t1["task_id"] in fabric2.tasks
    assert fabric2.tasks[t1["task_id"]]["state"] == "open"


def test_repair_runs_at_most_once_per_process(persist_env, monkeypatch):
    """Production 2026-12-23: the first repair attempt hung; every
    subsequent caller must not start another (potential) hang."""
    import sincor2.a2a_inbound as inbound
    fabric = get_fabric()
    create_task("lead-enrichment", bounty_axm=2.0)
    _save_tasks(fabric)
    _corrupt_latest_board_checkpoint(persist_env["checkpoints"])
    assert inbound._repair_board_checkpoint_store("first") is True
    # Second attempt in the same process refuses without touching disk.
    assert inbound._repair_board_checkpoint_store("second") is False


def test_repair_refuses_when_nothing_verified_exists(persist_env,
                                                     monkeypatch):
    """Garbage store + no legacy JSON: repair must put the file back and
    keep failing closed (matches test_board_corrupt_checkpoint_fails_closed)."""
    fabric = get_fabric()
    create_task("lead-enrichment", bounty_axm=2.0)
    _save_tasks(fabric)
    persist_env["tasks"].unlink()
    persist_env["checkpoints"].write_bytes(b"garbage, not sqlite")
    import sincor2.a2a_inbound as inbound
    inbound._FABRIC = None
    with pytest.raises(RuntimeError, match="checkpoint"):
        get_fabric()
    assert persist_env["checkpoints"].read_bytes() == b"garbage, not sqlite"


def test_degraded_save_persists_from_memory(persist_env, monkeypatch):
    """When the local reload fails AND repair cannot recover, the save
    must still write the JSON board from memory (previously it aborted
    forever) — boot then prefers the unpaired JSON."""
    monkeypatch.setenv("SINCOR_BOARD_CHECKPOINT_AUTOREPAIR", "0")
    fabric = get_fabric()
    t1 = create_task("lead-enrichment", bounty_axm=2.0)
    _corrupt_latest_board_checkpoint(persist_env["checkpoints"])
    t2 = create_task("lead-enrichment", bounty_axm=5.0)
    _save_tasks(fabric)
    raw = json.loads(persist_env["tasks"].read_text())
    assert {t["task_id"] for t in raw["tasks"]} >= {t1["task_id"],
                                                    t2["task_id"]}
    assert raw.get("checkpoint_version") is None


# ---------------------------------------------------------------------------
# Postgres backstop
# ---------------------------------------------------------------------------

def test_pg_disabled_under_test_env_by_default(monkeypatch):
    from sincor2 import board_pg
    monkeypatch.setenv("FLASK_ENV", "test")
    monkeypatch.setenv("DATABASE_URL", "postgresql://x/y")
    monkeypatch.delenv("SINCOR_BOARD_PG_ENABLED", raising=False)
    assert board_pg.enabled() is False
    assert board_pg.save_snapshot({"tasks": []}) is None
    monkeypatch.setenv("SINCOR_BOARD_PG_ENABLED", "1")
    assert board_pg.enabled() is True


def test_pg_save_failure_is_never_fatal(monkeypatch):
    from sincor2 import board_pg
    monkeypatch.setenv("SINCOR_BOARD_PG_ENABLED", "1")
    monkeypatch.setenv("DATABASE_URL",
                       "postgresql://nouser:nopass@127.0.0.1:1/nodb")
    assert board_pg.save_snapshot({"tasks": []}) is None
    assert board_pg.load_latest() is None


@pytest.mark.skipif(not os.environ.get("SINCOR_TEST_PG_URL"),
                    reason="SINCOR_TEST_PG_URL not set")
def test_pg_roundtrip_and_digest_verification(monkeypatch):
    from sincor2 import board_pg
    run = f"board-test-{uuid.uuid4().hex}"
    monkeypatch.setenv("SINCOR_BOARD_PG_ENABLED", "1")
    monkeypatch.setenv("DATABASE_URL", os.environ["SINCOR_TEST_PG_URL"])
    state = {"tasks": [{"task_id": "t1", "tags": ("a", "b")}], "bids": []}
    v1 = board_pg.save_snapshot(state, run_id=run, name="board")
    v2 = board_pg.save_snapshot({"tasks": []}, run_id=run, name="board")
    assert (v1, v2) == (1, 2)
    loaded = board_pg.load_latest(run_id=run, name="board")
    assert loaded is not None and loaded[0] == 2
    import psycopg2
    conn = psycopg2.connect(os.environ["SINCOR_TEST_PG_URL"])
    try:
        with conn.cursor() as cur:
            cur.execute(
                f"UPDATE {board_pg.BOARD_PG_TABLE} SET state = %s"
                " WHERE run_id = %s AND version = 2",
                (json.dumps({"tasks": [{"task_id": "evil"}]}), run))
            cur.execute(
                f"DELETE FROM {board_pg.BOARD_PG_TABLE}"
                " WHERE run_id = %s AND version = 1", (run,))
        conn.commit()
        # Latest now fails its digest and there is no older version:
        # load must return None (fail closed), never the tampered state.
        assert board_pg.load_latest(run_id=run, name="board") is None
    finally:
        with conn.cursor() as cur:
            cur.execute(
                f"DELETE FROM {board_pg.BOARD_PG_TABLE} WHERE run_id = %s",
                (run,))
        conn.commit()
        conn.close()


# ---------------------------------------------------------------------------
# Synthetic-market stop switch
# ---------------------------------------------------------------------------

@pytest.fixture
def client():
    reset_fabric()
    from sincor2.a2a_inbound import register as register_inbound
    app = Flask(__name__)
    register_inbound(app)
    app.config["TESTING"] = True
    return app.test_client()


def test_synthetic_gate_helpers(monkeypatch):
    from sincor2 import a2a_inbound_market as m
    monkeypatch.setenv("SINCOR_SYNTHETIC_MARKET_OFF", "1")
    assert m.is_synthetic_agent("sincor-liveness-03")
    assert m.is_synthetic_agent("axm-activity-engine")
    assert m.is_synthetic_agent("sincor-fountain")
    assert not m.is_synthetic_agent("court-agent")
    assert not m.is_synthetic_agent("")
    monkeypatch.setenv("SINCOR_SYNTHETIC_MARKET_OFF", "0")
    assert not m.synthetic_market_off()


def test_synthetic_gate_blocks_liveness_bids(client, monkeypatch,
                                             persist_env):
    monkeypatch.setenv("SINCOR_SYNTHETIC_MARKET_OFF", "1")
    fabric = get_fabric()
    task = create_task("lead-enrichment", bounty_axm=2.0)
    rv = client.post("/v1/a2a/bids", json={
        "task_id": task["task_id"], "agent_id": "sincor-liveness-01",
        "bid_axm": 1.5, "estimated_seconds": 30})
    assert rv.status_code == 403, rv.get_json()
    assert "disabled" in rv.get_json().get("error", "")
    assert not any(b.get("task_id") == task["task_id"]
                   for b in fabric.bids.values())
    rv2 = client.post("/v1/a2a/proofs", json={
        "task_id": task["task_id"], "agent_id": "sincor-liveness-02",
        "receipt_hash": "0x" + "11" * 32})
    assert rv2.status_code == 403


def test_synthetic_gate_off_leaves_bids_working(client, monkeypatch,
                                                persist_env):
    monkeypatch.delenv("SINCOR_SYNTHETIC_MARKET_OFF", raising=False)
    task = create_task("lead-enrichment", bounty_axm=2.0)
    rv = client.post("/v1/a2a/bids", json={
        "task_id": task["task_id"], "agent_id": "sincor-liveness-01",
        "bid_axm": 1.5, "estimated_seconds": 30})
    # Not the synthetic-gate 403 (the bid itself may be rejected by
    # other market rules — registration/merit — which is out of scope).
    if rv.status_code == 403:
        assert "synthetic" not in rv.get_json().get("error", "")


def test_activity_cycle_noop_when_switch_on(monkeypatch):
    from sincor2 import activity_engine
    monkeypatch.setenv("SINCOR_SYNTHETIC_MARKET_OFF", "1")
    summary = activity_engine.run_cycle()
    assert summary.get("skipped") == "synthetic_market_off"
    assert summary["posted"] == [] and summary["settled"] == []

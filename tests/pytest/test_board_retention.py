"""Board retention regressions (2026-12-22).

The activity engine settles dozens of auctions an hour; without
retention the board JSON, the hash-bound checkpoint and the Postgres
backstop grow ~10 MB/day and every save copies the whole state.

Contract under test:

* retention is off by default (env unset / blank / <= 0 / unparsable);
* with ``SINCOR_BOARD_RETENTION_DAYS=N``, terminal tasks (settled /
  failed / expired) older than N days are dropped from the JSON board,
  from memory, and with their bids/commits/proofs;
* younger terminal tasks and ANY non-terminal task survive whatever
  their age;
* a pruned task is not resurrected by the next reload-merge-save.
"""

from __future__ import annotations

import json
import os
import tempfile
import time

import pytest

from sincor2.a2a_inbound import (
    _board_retention_days,
    _prune_board_retention,
    _save_tasks,
    get_fabric,
    reset_fabric,
)

DAY_MS = 86_400_000
_NOW_MS = int(time.time() * 1000)


@pytest.fixture(autouse=True)
def _isolated_state(monkeypatch):
    import sincor2.a2a_bounty_pool as pool_mod
    from sincor2 import kya_registry as kya

    kya_dir = tempfile.mkdtemp(prefix="retention_kya_")
    monkeypatch.setenv("KYA_STORE_PATH", os.path.join(kya_dir, "kya.json"))
    monkeypatch.setenv("SINCOR_DATA_DIR", kya_dir)
    monkeypatch.delenv("SINCOR_BOARD_RETENTION_DAYS", raising=False)
    monkeypatch.delenv("SINCOR_BOARD_RETENTION_MAX_PER_SAVE", raising=False)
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
    tasks_path = tmp_path / "a2a_tasks.json"
    monkeypatch.setenv("SINCOR_A2A_TASKS_PATH", str(tasks_path))
    monkeypatch.setenv("SINCOR_MARKETPLACE_CHECKPOINT_PATH",
                       str(tmp_path / "checkpoints.db"))
    monkeypatch.setenv("SINCOR_BOUNTY_POOL_PATH", str(tmp_path / "pool.json"))
    monkeypatch.setenv("SINCOR_BOARD_CHECKPOINT_AUTOREPAIR", "1")
    monkeypatch.delenv("DATABASE_URL", raising=False)
    import sincor2.a2a_inbound as inbound
    inbound._REPAIR_STATE["attempted"] = False
    return tasks_path


def _seed(fabric, task_id, *, state, age_days, with_bid=True):
    now = _NOW_MS
    task = {
        "task_id": task_id,
        "state": state,
        "created_at": now - age_days * DAY_MS,
        "title": task_id,
    }
    if state in ("settled", "failed"):
        task["settled_at"] = now - age_days * DAY_MS
    if state == "expired":
        task["expired_at"] = now - age_days * DAY_MS
    fabric.tasks[task_id] = task
    if with_bid:
        fabric.bids[f"bid-{task_id}"] = {
            "bid_id": f"bid-{task_id}", "task_id": task_id, "agent_id": "a"}
    return task


def _saved_ids(tasks_path):
    data = json.loads(tasks_path.read_text())
    return {t["task_id"] for t in data["tasks"]}


def test_retention_disabled_by_default(monkeypatch):
    monkeypatch.delenv("SINCOR_BOARD_RETENTION_DAYS", raising=False)
    assert _board_retention_days() == 0.0
    monkeypatch.setenv("SINCOR_BOARD_RETENTION_DAYS", "  ")
    assert _board_retention_days() == 0.0
    monkeypatch.setenv("SINCOR_BOARD_RETENTION_DAYS", "0")
    assert _board_retention_days() == 0.0
    monkeypatch.setenv("SINCOR_BOARD_RETENTION_DAYS", "-3")
    assert _board_retention_days() == 0.0
    monkeypatch.setenv("SINCOR_BOARD_RETENTION_DAYS", "seven")
    assert _board_retention_days() == 0.0
    monkeypatch.setenv("SINCOR_BOARD_RETENTION_DAYS", "7")
    assert _board_retention_days() == 7.0


def test_prune_only_old_terminal_tasks(persist_env, monkeypatch):
    fabric = get_fabric()
    _seed(fabric, "t-old-settled", state="settled", age_days=8)
    _seed(fabric, "t-old-expired", state="expired", age_days=30)
    _seed(fabric, "t-old-failed", state="failed", age_days=9)
    _seed(fabric, "t-young-settled", state="settled", age_days=6)
    _seed(fabric, "t-old-open", state="open", age_days=90)
    _seed(fabric, "t-old-auction", state="auction", age_days=90)

    _save_tasks(fabric)  # retention off: nothing pruned
    assert _saved_ids(persist_env) == {
        "t-old-settled", "t-old-expired", "t-old-failed",
        "t-young-settled", "t-old-open", "t-old-auction"}

    monkeypatch.setenv("SINCOR_BOARD_RETENTION_DAYS", "7")
    _save_tasks(fabric)
    saved = _saved_ids(persist_env)
    assert saved == {"t-young-settled", "t-old-open", "t-old-auction"}
    # memory shrank too, with dependents
    assert "t-old-settled" not in fabric.tasks
    assert "bid-t-old-settled" not in fabric.bids
    assert "bid-t-young-settled" in fabric.bids
    assert "bid-t-old-open" in fabric.bids


def test_pruned_task_not_resurrected_on_next_save(persist_env, monkeypatch):
    fabric = get_fabric()
    _seed(fabric, "t-old-settled", state="settled", age_days=10)
    _seed(fabric, "t-open", state="open", age_days=1)
    _save_tasks(fabric)
    monkeypatch.setenv("SINCOR_BOARD_RETENTION_DAYS", "7")
    _save_tasks(fabric)
    assert "t-old-settled" not in _saved_ids(persist_env)
    # A later save re-reads the (older) checkpoint/JSON merge sources;
    # the pruned task must stay deleted.
    _save_tasks(fabric)
    assert _saved_ids(persist_env) == {"t-open"}


def test_prune_limit_bounds_work_per_save(monkeypatch):
    from sincor2.a2a_inbound import Fabric

    fabric = Fabric()
    now = _NOW_MS
    merged = {"tasks": {}, "bids": {}, "commits": {}, "proofs": {}}
    for i in range(10):
        _seed(fabric, f"t{i}", state="settled", age_days=40)
        merged["tasks"][f"t{i}"] = fabric.tasks[f"t{i}"]
    monkeypatch.setenv("SINCOR_BOARD_RETENTION_DAYS", "7")
    monkeypatch.setenv("SINCOR_BOARD_RETENTION_MAX_PER_SAVE", "4")
    assert _prune_board_retention(merged, fabric, now) == 4
    assert len(merged["tasks"]) == 6
    assert _prune_board_retention(merged, fabric, now) == 4
    assert _prune_board_retention(merged, fabric, now) == 2
    assert merged["tasks"] == {}


def test_undated_terminal_task_is_kept(monkeypatch):
    from sincor2.a2a_inbound import Fabric

    fabric = Fabric()
    fabric.tasks["t"] = {"task_id": "t", "state": "settled"}
    merged = {"tasks": dict(fabric.tasks), "bids": {}, "commits": {},
              "proofs": {}}
    monkeypatch.setenv("SINCOR_BOARD_RETENTION_DAYS", "7")
    assert _prune_board_retention(merged, fabric, _NOW_MS) == 0
    assert "t" in merged["tasks"]

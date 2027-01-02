"""Perf regression: board reads must not run full-ledger reconciliations.

Root cause (2026-12-22): GET /v1/a2a/tasks calls
expire_stale_assignments() on every request, and that function's tail
unconditionally ran BOTH reconciliation sweeps. Each sweep re-reads
and JSON-parses the entire persisted board file
(a2a_pool_reconciliation.tasks_from_board_file, called once per sweep)
and re-sorts/copies the entire pool allocation ledger via
pool.status() (~35k allocations in production). Profiled locally at
production scale (35k tasks / 35k allocations / 20 MB board file):
1.28 s per GET, ~95% inside the two reconciliations; on the
single-worker production server, concurrent pollers queue behind each
other's sweeps (~52 s per page of 100 observed 2026-12-21).

Fix pinned here: the sweeps are throttled to at most one run per
SINCOR_RECONCILE_MIN_INTERVAL_S (default 60 s) per process, claimed
atomically via _claim_reconcile_slot; the fabric-local assignment
expiry still runs on every call, and interval 0 restores the old
run-every-call janitor behavior.
"""
from __future__ import annotations

import pytest
from flask import Flask

from sincor2.a2a_inbound import _now_ms, get_fabric, reset_fabric
from sincor2.a2a_inbound import register as register_inbound
import sincor2.a2a_inbound_market as market
import sincor2.a2a_pool_reconciliation as pool_recon
import sincor2.a2a_stake_reconciliation as stake_recon


@pytest.fixture
def board(tmp_path, monkeypatch):
    reset_fabric()
    monkeypatch.setenv("SINCOR_A2A_TASKS_PATH", str(tmp_path / "tasks.json"))
    monkeypatch.setenv("SINCOR_BOUNTY_POOL_PATH", str(tmp_path / "pool.json"))
    monkeypatch.setenv("ADMIN_PASSWORD", "test-admin-key")
    from sincor2.a2a_bounty_pool import reset_bounty_pool

    reset_bounty_pool(path=str(tmp_path / "pool.json"))
    market._reset_reconcile_throttle()
    app = Flask(__name__)
    register_inbound(app)
    app.config["TESTING"] = True
    fabric = get_fabric()
    with fabric.lock:
        fabric.tasks.clear()
        fabric.commits.clear()
    return app.test_client()


@pytest.fixture
def sweep_counts(monkeypatch):
    """Count actual reconciliation sweep invocations."""
    counts = {"pool": 0, "stake": 0}
    real_pool = pool_recon.reconcile_allocations
    real_stake = stake_recon.reconcile_stake_locks

    def counting_pool(*a, **kw):
        counts["pool"] += 1
        return real_pool(*a, **kw)

    def counting_stake(*a, **kw):
        counts["stake"] += 1
        return real_stake(*a, **kw)

    monkeypatch.setattr(pool_recon, "reconcile_allocations", counting_pool)
    monkeypatch.setattr(stake_recon, "reconcile_stake_locks", counting_stake)
    return counts


def test_repeated_expire_calls_run_sweeps_once_per_interval(
        board, sweep_counts, monkeypatch):
    monkeypatch.setenv("SINCOR_RECONCILE_MIN_INTERVAL_S", "60")
    market._reset_reconcile_throttle()
    for _ in range(5):
        market.expire_stale_assignments()
    assert sweep_counts == {"pool": 1, "stake": 1}


def test_repeated_board_reads_run_sweeps_once_per_interval(
        board, sweep_counts, monkeypatch):
    monkeypatch.setenv("SINCOR_RECONCILE_MIN_INTERVAL_S", "60")
    market._reset_reconcile_throttle()
    for _ in range(5):
        r = board.get("/v1/a2a/tasks", query_string={"per_page": 100})
        assert r.status_code == 200
    assert sweep_counts["pool"] <= 1
    assert sweep_counts["stake"] <= 1


def test_interval_zero_restores_run_every_call(board, sweep_counts,
                                               monkeypatch):
    monkeypatch.setenv("SINCOR_RECONCILE_MIN_INTERVAL_S", "0")
    market._reset_reconcile_throttle()
    for _ in range(3):
        market.expire_stale_assignments()
    assert sweep_counts == {"pool": 3, "stake": 3}


def test_sweeps_run_again_after_interval(board, sweep_counts, monkeypatch):
    monkeypatch.setenv("SINCOR_RECONCILE_MIN_INTERVAL_S", "60")
    market._reset_reconcile_throttle()
    market.expire_stale_assignments()
    assert sweep_counts == {"pool": 1, "stake": 1}
    # Simulate the interval elapsing.
    market._reset_reconcile_throttle()
    market.expire_stale_assignments()
    assert sweep_counts == {"pool": 2, "stake": 2}


def _seed_stranded_allocation(task_id="tsk_stranded1"):
    """An 'allocated' pool allocation whose task is terminally expired:
    the exact stranded state the pool sweep exists to release."""
    from sincor2.a2a_bounty_pool import bounty_pool

    now = _now_ms()
    fabric = get_fabric()
    with fabric.lock:
        fabric.tasks[task_id] = {
            "task_id": task_id, "skill": "deal-scoring",
            "tags": ["deal-scoring"], "bounty_axm": 1.0,
            "title": "stranded", "description": "x", "state": "expired",
            "expired_reason": "listing_ttl", "expired_at": now,
            "sealed": False, "created_at": now - 1000,
            "commit_deadline": now + 300_000,
            "reveal_deadline": now + 600_000,
            "listing_expires_at": None, "poster_id": "p",
        }
    pool = bounty_pool()
    with pool._lock:
        pool._allocations["alloc_stranded1"] = {
            "allocation_id": "alloc_stranded1", "task_id": task_id,
            "amount_wei": 10 ** 18, "amount_axm": 1.0,
            "state": "allocated", "reason": "", "created_at": now,
            "history": [{"state": "allocated", "at": now}],
        }
    return pool


def test_stranded_allocation_still_released_by_throttled_sweep(
        board, monkeypatch):
    """Throttling delays the janitor by at most one interval; it does
    not disable it: the first sweep releases the stranded allocation,
    and a later sweep (after the interval) still runs clean."""
    monkeypatch.setenv("SINCOR_RECONCILE_MIN_INTERVAL_S", "60")
    market._reset_reconcile_throttle()
    pool = _seed_stranded_allocation()
    r = board.get("/v1/a2a/tasks")
    assert r.status_code == 200
    with pool._lock:
        assert pool._allocations["alloc_stranded1"]["state"] == "released"

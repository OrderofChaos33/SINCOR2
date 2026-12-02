"""Stake-lock reconciliation: orphaned locks, excluded bidders, TTL closes.

Regression coverage for the 2026-12-01 liveness-02 diagnosis
(``liveness-02-lock-diagnosis-2026-12-01.md``): agent stake locks
orphan permanently when their tasks leave the task store, because
every release path in the codebase is driven by a live task record
and no reconciliation sweep existed for stake locks (the bounty pool
has one: ``reconcile_allocations``).  Agent sincor-liveness-02 ended
up with 89.726 of 90.000 AXM locked against tasks that return 404.

Three leaks are reproduced here against the REAL code paths:

1. A lock whose task vanished from the fabric is never released
   (fixed by the stake-lock reconciliation sweep on the
   ``expire_stale_assignments`` cadence, mirroring the pool sweep).
2. ``close_auction``'s anti-gaming re-check excludes revealed bids,
   and the excluded bidders' locks were never released — in the
   no-candidate branch (task expires) or the winner branch — despite
   the in-code comment claiming excluded bids are "simply losers
   (stake released by the normal loser path)".
3. ``refresh_stale_listings``' listing_ttl branch expired committed
   tasks directly, with no stake settlement at all (no ghost slash,
   no loser release), orphaning every lock on the task.

The sweep's exclusion set is the design: locks on tasks that are
assigned-awaiting-proof, sybil-held, or disputed are NEVER released
by the sweep.
"""
from __future__ import annotations

import os

import pytest

from sincor2 import axm_antigaming as ag
from sincor2.a2a_inbound import _now_ms, get_fabric
from sincor2.a2a_inbound_market import (
    close_auction,
    commit_bid,
    create_task,
    expire_stale_assignments,
    refresh_stale_listings,
    sealed_commitment,
)
from sincor2.onchain.stake_ledger import stake_ledger

ONE_AXM = 10 ** 18


@pytest.fixture
def iso(tmp_path, monkeypatch):
    """Isolated fabric + stake ledger + antigaming store + pool."""
    from sincor2.a2a_bounty_pool import reset_bounty_pool
    from sincor2.a2a_inbound import reset_fabric
    from sincor2.onchain.stake_ledger import reset_stake_ledger

    reset_fabric()
    reset_stake_ledger(path=str(tmp_path / "stake.json"))
    reset_bounty_pool(path=str(tmp_path / "pool.json"))
    store = ag.reset_antigaming_store(path=str(tmp_path / "antigaming.json"))
    monkeypatch.setenv("AXM_AG_MAX_BIDS_PER_HOUR", "1000")
    monkeypatch.setenv("AXM_AG_MAX_WINS_PER_HOUR", "1000")
    monkeypatch.setenv("AXM_AG_MAX_CONSECUTIVE_WINS", "3")
    monkeypatch.setenv("AXM_AG_MAX_PAIR_CONSECUTIVE", "2")
    monkeypatch.setenv("AXM_AG_MAX_PAIR_WINS_PER_WINDOW", "1000")
    return store


def _agent(agent_id, tags=("gig",)):
    fabric = get_fabric()
    fabric.agents[agent_id] = {
        "agent_id": agent_id,
        "capability_tags": list(tags),
        "last_heartbeat": _now_ms(),
        "reputation": 0.5,
        "wallet": "0x" + agent_id.encode().hex().ljust(40, "0")[:40],
    }
    stake_ledger().deposit(agent_id, 100 * ONE_AXM)


def _lock(agent_id, task_id, bounty_axm=2.0):
    """A real commit lock (fresh agent, R=0: locks bounty * 50 %)."""
    return stake_ledger().lock_for_commit(
        agent_id, task_id, int(bounty_axm * ONE_AXM))


def _locked(agent_id, task_id):
    return stake_ledger().locked_for(agent_id, task_id)


# --- 1. The reconciliation sweep ---------------------------------------------

def test_orphan_lock_on_vanished_task_released_by_sweep(iso):
    from sincor2.a2a_stake_reconciliation import reconcile_stake_locks

    _agent("orphan-a")
    locked = _lock("orphan-a", "tsk_gone")
    assert locked == ONE_AXM  # 50 % of the 2.0 AXM bounty, R = 0
    assert _locked("orphan-a", "tsk_gone") == ONE_AXM
    avail_before = int(stake_ledger().balance_of("orphan-a")["available_wei"])

    # Dry run: classifies, touches nothing.
    report = reconcile_stake_locks(tasks={}, apply=False)
    assert report["dry_run"] is True
    rows = [r for r in report["actions"] if r["task_id"] == "tsk_gone"]
    assert len(rows) == 1
    assert rows[0]["classification"] == "release"
    assert rows[0]["applied"] is False
    assert _locked("orphan-a", "tsk_gone") == ONE_AXM

    # Apply: the lock is released through the ledger, journaled as an
    # orphan release (auditable), and availability is restored exactly.
    report = reconcile_stake_locks(tasks={}, apply=True)
    rows = [r for r in report["actions"] if r["task_id"] == "tsk_gone"]
    assert rows[0]["applied"] is True
    assert rows[0]["result"] == "released_orphan"
    assert _locked("orphan-a", "tsk_gone") == 0
    bal = stake_ledger().balance_of("orphan-a")
    assert int(bal["available_wei"]) == avail_before + ONE_AXM
    assert bal["slashed_wei"] == "0"  # released, never slashed
    events = [e for e in stake_ledger()._data["events"]
              if e.get("kind") == "release_orphan"
              and e.get("task_id") == "tsk_gone"]
    assert len(events) == 1
    assert events[0]["agent_id"] == "orphan-a"
    assert events[0]["amount_wei"] == str(ONE_AXM)

    # Idempotent: a second sweep finds nothing to do.
    report = reconcile_stake_locks(tasks={}, apply=True)
    assert report["scanned_locks"] == 0


def test_sweep_never_releases_excluded_tasks(iso, monkeypatch):
    from sincor2.a2a_stake_reconciliation import reconcile_stake_locks

    tasks = {}
    cases = {}

    def plant(agent_id, task_id, task):
        _agent(agent_id)
        _lock(agent_id, task_id)
        tasks[task_id] = task
        cases[task_id] = agent_id

    # Live, non-terminal states: untouched.
    plant("a-open", "t_open", {"task_id": "t_open", "state": "open"})
    plant("a-auction", "t_auction", {"task_id": "t_auction", "state": "auction"})
    # Assigned-awaiting-proof: the winner's lock is settlement-pending.
    plant("a-assigned", "t_assigned",
          {"task_id": "t_assigned", "state": "assigned"})
    # Sybil-held: payout under admin review, stake must stay put.
    plant("a-held", "t_held",
          {"task_id": "t_held", "state": "held",
           "sybil_hold": {"reason": "review", "held_at": 1}})
    # Settled but NO payout recorded: a state the settle paths never
    # produce — flag for manual review, touch nothing (pool precedent).
    plant("a-settled-nopay", "t_settled_nopay",
          {"task_id": "t_settled_nopay", "state": "settled"})
    # Task record with no state at all: refuse to guess.
    plant("a-stateless", "t_stateless", {"task_id": "t_stateless"})

    # Disputed: an adjudication already ran on this task (the loser's
    # lock survives here only as a fixture for the winner's consumed
    # one); the sweep must not second-guess the adjudicator.
    _agent("win-a")
    _agent("lose-b")
    _lock("win-a", "t_disputed")
    _lock("lose-b", "t_disputed")
    monkeypatch.setenv("SINCOR_ADJUDICATOR_ID", "adjudicator-1")
    stake_ledger().adjudicate("win-a", "t_disputed", upheld=False,
                              adjudicator="adjudicator-1")
    assert _locked("win-a", "t_disputed") == 0  # adjudication consumed it
    tasks["t_disputed"] = {"task_id": "t_disputed", "state": "expired"}
    cases["t_disputed"] = "lose-b"

    report = reconcile_stake_locks(tasks=tasks, apply=True)
    by_task = {r["task_id"]: r for r in report["actions"]}
    for task_id, agent_id in cases.items():
        assert _locked(agent_id, task_id) == ONE_AXM, task_id
        assert by_task[task_id]["applied"] is False, task_id
    assert by_task["t_open"]["classification"] == "live"
    assert by_task["t_assigned"]["classification"] == "live"
    assert by_task["t_held"]["classification"] == "live"
    assert by_task["t_disputed"]["classification"] == "manual_review"
    assert by_task["t_settled_nopay"]["classification"] == "manual_review"
    assert by_task["t_stateless"]["classification"] == "manual_review"


def test_sweep_releases_terminal_tasks_with_no_pending_settlement(iso):
    from sincor2.a2a_stake_reconciliation import reconcile_stake_locks

    tasks = {}

    def plant(agent_id, task_id, task):
        _agent(agent_id)
        _lock(agent_id, task_id)
        tasks[task_id] = task

    plant("a-expired", "t_expired",
          {"task_id": "t_expired", "state": "expired",
           "expired_reason": "auction_timeout"})
    plant("a-rejected", "t_rejected",
          {"task_id": "t_rejected", "state": "rejected"})
    plant("a-canceled", "t_canceled",
          {"task_id": "t_canceled", "state": "canceled"})
    # Settled WITH a recorded payout: settlement is complete, so a
    # surviving lock has no pending settlement — release it.
    plant("a-settled", "t_settled",
          {"task_id": "t_settled", "state": "settled", "payout_axm": 1.5,
           "settled_at": 123})

    report = reconcile_stake_locks(tasks=tasks, apply=True)
    by_task = {r["task_id"]: r for r in report["actions"]}
    for task_id, agent_id in (("t_expired", "a-expired"),
                              ("t_rejected", "a-rejected"),
                              ("t_canceled", "a-canceled"),
                              ("t_settled", "a-settled")):
        assert by_task[task_id]["classification"] == "release", task_id
        assert by_task[task_id]["applied"] is True, task_id
        assert _locked(agent_id, task_id) == 0, task_id


def test_sweep_runs_on_expire_stale_assignments_cadence(iso):
    _agent("wire-a")
    _lock("wire-a", "tsk_nowhere")  # absent from fabric and board alike
    assert _locked("wire-a", "tsk_nowhere") == ONE_AXM
    expire_stale_assignments()
    assert _locked("wire-a", "tsk_nowhere") == 0


# --- 2. close_auction excluded bidders ----------------------------------------

def _plant_bid(task_id, bid_id, agent_id, bid_axm, score):
    fabric = get_fabric()
    fabric.bids[bid_id] = {
        "bid_id": bid_id,
        "task_id": task_id,
        "agent_id": agent_id,
        "bid_axm": bid_axm,
        "score": score,
        "received_at": _now_ms(),
        "revealed": True,
    }


def test_excluded_bidder_lock_released_on_no_candidate_close(iso):
    # A bid committed BEFORE the anti-gaming guard existed (planted
    # directly, lock taken) on an anonymous-poster bounty task: winner
    # selection excludes it, the auction expires with no winner — and
    # the bidder's lock must be released as a loser's, not orphaned.
    _agent("sneaky")
    task = create_task("gig", tags=["gig"], bounty_axm=1.0, sealed=False)
    task_id = task["task_id"]
    assert task.get("poster_id") is None
    _lock("sneaky", task_id, bounty_axm=1.0)
    assert _locked("sneaky", task_id) == ONE_AXM // 2
    _plant_bid(task_id, "bid_legacy1", "sneaky", 0.9, 999.0)
    get_fabric().tasks[task_id]["auction_closes_at"] = _now_ms() - 1

    snap = close_auction(task_id)
    assert snap["state"] == "expired"
    assert snap.get("assigned_to") is None
    assert _locked("sneaky", task_id) == 0
    bal = stake_ledger().balance_of("sneaky")
    assert bal["slashed_wei"] == "0"  # released as a loser, not slashed


def test_excluded_self_bid_lock_released_when_winner_chosen(iso):
    # The poster bids on their own task (planted pre-guard, lock
    # taken): excluded at winner selection while an honest bidder
    # wins. The excluded self-bid is "simply a loser" per the close
    # path's own comment — its lock is released; the winner's stays.
    _agent("posterX")
    _agent("honest")
    task = create_task("gig", tags=["gig"], bounty_axm=1.0, sealed=False,
                       poster_id="posterX")
    task_id = task["task_id"]
    _lock("posterX", task_id, bounty_axm=1.0)
    _lock("honest", task_id, bounty_axm=1.0)
    _plant_bid(task_id, "bid_self", "posterX", 0.5, 50.0)
    _plant_bid(task_id, "bid_honest", "honest", 0.9, 10.0)
    get_fabric().tasks[task_id]["auction_closes_at"] = _now_ms() - 1

    snap = close_auction(task_id)
    assert snap["state"] == "assigned"
    assert snap["assigned_to"] == "honest"
    assert _locked("posterX", task_id) == 0  # excluded -> loser release
    assert _locked("honest", task_id) == ONE_AXM // 2  # winner held


# --- 3. listing_ttl branch -----------------------------------------------------

def _commit(task_id, agent_id, bid_axm=0.9):
    salt = os.urandom(32)
    price_wei = int(round(float(bid_axm) * 1e18))
    commitment = "0x" + sealed_commitment(price_wei, salt, agent_id).hex()
    return commit_bid(task_id, agent_id, commitment)


def test_ttl_expiry_of_committed_task_settles_stake(iso):
    # A sealed task that received an unrevealed commit reaches its
    # 24h listing TTL. The TTL branch used to expire it inline with
    # no stake settlement, orphaning the commit lock; now the task is
    # settled by close_auction (the stake-settlement owner): the
    # ghost commit is slashed 100 % by the existing ghost rule.
    _agent("posterT")
    _agent("committer")
    task = create_task("gig", tags=["gig"], bounty_axm=1.0, sealed=True,
                       poster_id="posterT")
    task_id = task["task_id"]
    _commit(task_id, "committer")
    locked = _locked("committer", task_id)
    assert locked == ONE_AXM // 2

    fabric = get_fabric()
    with fabric.lock:
        record = fabric.tasks[task_id]
        record["listing_expires_at"] = _now_ms() - 1
        # By the time a 24h TTL fires, the 5+5-minute sealed windows
        # are long past — the state production actually presents.
        record["commit_deadline"] = _now_ms() - 1000
        record["reveal_deadline"] = _now_ms() - 1

    changed = refresh_stale_listings()
    assert any(c["task_id"] == task_id for c in changed)
    record = get_fabric().tasks[task_id]
    assert record["state"] == "expired"
    assert record.get("expired_reason") == "auction_timeout"  # close path
    assert _locked("committer", task_id) == 0
    bal = stake_ledger().balance_of("committer")
    assert bal["slashed_wei"] == str(locked)  # ghost slash, exactly once


def test_ttl_expiry_of_uncommitted_task_unchanged(iso):
    # Control: a task with NO commits still expires inline via the
    # listing_ttl branch, exactly as before — no close is forced.
    _agent("posterT")
    task = create_task("gig", tags=["gig"], bounty_axm=1.0, sealed=False,
                       poster_id="posterT")
    task_id = task["task_id"]
    fabric = get_fabric()
    with fabric.lock:
        fabric.tasks[task_id]["listing_expires_at"] = _now_ms() - 1
    changed = refresh_stale_listings()
    assert any(c["task_id"] == task_id for c in changed)
    record = get_fabric().tasks[task_id]
    assert record["state"] == "expired"
    assert record.get("expired_reason") == "listing_ttl"

"""Stake-lock reconciliation (orphaned-lock sweeper).

Every stake release in the marketplace lifecycle is driven by a live
task record: losers at ``close_auction``, the winner at proof
settlement, sybil-hold paths, adjudication.  Fail-safe means a
swallowed failure is logged and the lifecycle moves on *by design* —
but it also means a lock whose settlement call was swallowed (or
whose task record left the task store entirely — a restart/rehydrate
or pruning event) is orphaned forever: nothing ever iterates the
ledger's lock map against the task store.  That is how
sincor-liveness-02 accumulated 89.726 of 90.000 AXM in locks against
tasks that no longer exist (diagnosis:
``liveness-02-lock-diagnosis-2026-12-01.md``).

This module is the missing sweeper, mirroring the bounty pool's
``a2a_pool_reconciliation.reconcile_allocations`` — the accepted
in-repo pattern for exactly this failure mode.  For every live lock
it joins against the holder task's state and classifies:

- task live (any non-terminal state) -> leave untouched.  This
  includes the exclusion set, which is the whole design:
  ``assigned`` tasks are assigned-awaiting-proof (the winner's lock
  is settlement-pending by protocol), and sybil-held tasks (state
  ``held`` or carrying a ``sybil_hold`` record) are under admin
  review — the sweep never releases either;
- task record gone (absent from the fabric and the board file), or
  terminal (expired / rejected / canceled) with no payout possible,
  or settled WITH a recorded payout (settlement complete, so no
  settlement is pending) -> ``release`` through the ledger's
  ``release_orphan`` path, journaled as an orphan release so it is
  auditable and distinguishable from a lifecycle release;
- disputed tasks — any task carrying an adjudication/slash record
  in the ledger journal — and tasks settled with NO payout recorded
  (a state the settle paths never produce), and task records with
  no state at all -> ``manual_review``: flag and touch nothing.
  The sweep does not guess on the money path and never second-
  guesses an adjudicator.

The sweep is idempotent: released locks leave the lock map, so a
second run finds nothing to do.  It runs automatically, fail-safe,
at the tail of
:func:`sincor2.a2a_inbound_market.expire_stale_assignments` — the
existing sweeper cadence the pool sweep already rides (agent
heartbeats + board reads).
"""

from __future__ import annotations

import logging
from typing import Any, Dict, List, Optional

logger = logging.getLogger(__name__)

# Terminal task states, mirrored from
# sincor2.a2a_bounty_pool._TERMINAL_TASK_STATES (kept local so this
# module never has to reach into the pool's privates) — the same set
# a2a_pool_reconciliation uses.
TERMINAL_TASK_STATES = {"settled", "expired", "rejected", "canceled"}

CLASS_LIVE = "live"
CLASS_RELEASE = "release"
CLASS_MANUAL_REVIEW = "manual_review"


def _task_state(task: Dict[str, Any]) -> str:
    return str(task.get("state") or task.get("status") or "").strip().lower()


def _payout_recorded(task: Dict[str, Any]) -> bool:
    """True when the task carries settlement payout evidence.

    Mirrors ``a2a_pool_reconciliation._payout_recorded``: the settle
    paths stamp ``payout_axm`` (and ``settled_at``) in the same lock
    block that flips the state to ``settled``, so either field is
    reliable evidence the payout happened and settlement is complete.
    """
    return task.get("payout_axm") is not None or task.get("settled_at") is not None


def classify_lock(task: Optional[Dict[str, Any]],
                  adjudicated: bool = False) -> "tuple[str, str]":
    """(classification, reason) for one live lock's holder task."""
    if task is None:
        return CLASS_RELEASE, (
            "task record missing from the fabric; no settlement path "
            "can ever run, release owed")
    state = _task_state(task)
    if not state:
        return CLASS_MANUAL_REVIEW, (
            "task record carries no state; refusing to guess")
    if state == "held" or task.get("sybil_hold"):
        return CLASS_LIVE, (
            "task is sybil-held; stake held for admin review (excluded)")
    if state not in TERMINAL_TASK_STATES:
        # open / auction / assigned / any other live state.  Assigned
        # is assigned-awaiting-proof: the winner's lock is the
        # settlement bond and is excluded by design.
        return CLASS_LIVE, f"task state {state!r} is not terminal"
    if adjudicated:
        return CLASS_MANUAL_REVIEW, (
            "task carries an adjudication record; its stake belongs "
            "to the adjudicator's ruling, not the sweeper (excluded)")
    if state == "settled":
        if _payout_recorded(task):
            return CLASS_RELEASE, (
                "task settled with a recorded payout; settlement "
                "complete, no pending settlement, release owed")
        return CLASS_MANUAL_REVIEW, (
            "task settled but no payout recorded (payout_axm/settled_at "
            "absent); the settle paths never produce this state")
    detail = f" ({task.get('expired_reason')})" if task.get("expired_reason") else ""
    return CLASS_RELEASE, (
        f"task {state}{detail}; terminal with no payout, release owed")


def _snapshot_tasks(
        tasks: Optional[Dict[str, Dict[str, Any]]]) -> Dict[str, Dict[str, Any]]:
    """Resolve the task universe for one sweep.

    Mirrors ``a2a_pool_reconciliation._snapshot_tasks``: an explicit
    mapping wins (tests, operator tooling); otherwise the persisted
    board file is the base and the in-process fabric — the live truth
    inside the server — overlays it.
    """
    if tasks is not None:
        return dict(tasks)
    from sincor2.a2a_pool_reconciliation import tasks_from_board_file

    out = tasks_from_board_file()
    try:
        from sincor2.a2a_inbound import get_fabric

        fabric = get_fabric()
        with fabric.lock:
            for task_id, task in fabric.tasks.items():
                out[str(task_id)] = dict(task)
    except Exception as err:  # fabric unavailable (e.g. CLI before boot)
        logger.debug("stake reconciliation: fabric snapshot skipped: %s", err)
    return out


def reconcile_stake_locks(ledger: Any = None,
                          tasks: Optional[Dict[str, Dict[str, Any]]] = None,
                          apply: bool = False) -> Dict[str, Any]:
    """Classify every live stake lock against its holder task.

    ``apply=False`` (default) is a dry run: classifications and totals
    only, no ledger writes.  ``apply=True`` releases the ``release``
    class through the ledger's ``release_orphan`` path (journaled,
    auditable); ``manual_review`` rows are never applied.

    Per-lock failures during apply (e.g. a concurrent lifecycle
    transition consumed the lock first) are recorded on the row,
    never raised — ``release_orphan`` on a missing lock is a no-op
    returning 0, exactly as with the inline lifecycle calls.
    """
    if ledger is None:
        from sincor2.onchain.stake_ledger import stake_ledger

        ledger = stake_ledger()
    task_map = _snapshot_tasks(tasks)
    try:
        adjudicated_ids = ledger.adjudicated_task_ids()
    except Exception as err:  # older ledger shape: treat nothing as disputed
        logger.warning("stake reconciliation: adjudication scan failed: %s", err)
        adjudicated_ids = set()
    lock_map = ledger.lock_snapshot()
    locked_before_wei = sum(
        amount for locks in lock_map.values() for amount in locks.values())
    actions: List[Dict[str, Any]] = []
    totals_wei = {CLASS_RELEASE: 0, CLASS_MANUAL_REVIEW: 0, CLASS_LIVE: 0}
    for agent_id in sorted(lock_map):
        for task_id in sorted(lock_map[agent_id]):
            amount_wei = int(lock_map[agent_id][task_id])
            task = task_map.get(task_id)
            classification, reason = classify_lock(
                task, adjudicated=task_id in adjudicated_ids)
            totals_wei[classification] += amount_wei
            row: Dict[str, Any] = {
                "agent_id": agent_id,
                "task_id": task_id,
                "amount_axm": amount_wei / 1e18,
                "task_state": (_task_state(task) if task is not None
                               else None),
                "classification": classification,
                "reason": reason,
                "applied": False,
                "result": "planned" if classification == CLASS_RELEASE
                          else ("flagged" if classification == CLASS_MANUAL_REVIEW
                                else "untouched"),
            }
            if apply and classification == CLASS_RELEASE:
                try:
                    released = ledger.release_orphan(
                        agent_id, task_id, reason=reason)
                    if released:
                        row["applied"] = True
                        row["result"] = "released_orphan"
                    else:
                        row["result"] = "already_released"
                except Exception as err:  # lost race / ledger degraded
                    row["result"] = f"error: {err}"
                    logger.warning(
                        "stake reconciliation: release of %s lock on "
                        "task %s failed: %s", agent_id, task_id, err)
            actions.append(row)
    report: Dict[str, Any] = {
        "dry_run": not apply,
        "scanned_locks": len(actions),
        "actions": actions,
        "totals_axm": {k: v / 1e18 for k, v in totals_wei.items()},
        "locked_before_axm": locked_before_wei / 1e18,
    }
    if apply:
        after = ledger.lock_snapshot()
        report["locked_after_axm"] = sum(
            amount for locks in after.values()
            for amount in locks.values()) / 1e18
        acted = [r for r in actions if r["applied"]]
        if acted:
            logger.warning(
                "stake reconciliation applied: %s",
                ", ".join(f"released {r['amount_axm']:g} AXM orphan lock "
                          f"({r['agent_id']} on {r['task_id']})"
                          for r in acted))
    return report

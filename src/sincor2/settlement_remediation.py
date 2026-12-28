"""Court-order settlement remediation: sanctions + clawback (2026-12-27).

Applies Court's accountability order for the settlement fraud proved
by ``SETTLEMENT-WORK-AUDIT-2026-12-27.md``:

1. **Sanctions** — the 14 implicated identities (8 activity-engine
   posters, 6 liveness winners) are sanctioned in
   :mod:`sincor2.agent_sanctions` and the flag is stamped onto their
   fabric agent records.
2. **Clawback** — every pool allocation spent behind a fraud
   settlement is reversed in the bounty pool
   (:meth:`BountyPool.reverse_spend`): a new ``reverse`` journal entry
   per allocation, the amount returned to the pool's available
   balance, the original settlement records untouched.  Per-winner
   clawback totals (the ``payout_axm`` each winner was credited) are
   recorded as accountability events in the sanctions ledger.

A settlement counts as part of the fraud set when ALL of these hold
(the audit proved the conjunction identifies exactly the bookkeeping
loop — the engine has one settle path and it is the fraudulent one):

* task state is ``settled``;
* poster is one of the court-sanctioned poster identities;
* winner (``assigned_to``) is one of the court-sanctioned winners;
* the recorded ``deliverable_evidence.content_binding_sig`` is empty
  (true of 100% of the fraud set; any future settlement must carry a
  task-bound signature under the new gate, so this criterion cannot
  sweep in a post-gate legitimate settlement).

Idempotent: sanctions re-apply as no-ops, allocations already in the
``reversed`` state are skipped, and a per-task clawback marker in the
sanctions ledger prevents double events.  Safe to run on every boot.

Invocation: production boot (``a2a_bootstrap.install()``, gated on
``RAILWAY_ENVIRONMENT`` so tests and local runs never trigger it) and
the admin surface (``POST /v1/a2a/admin/settlement-remediation``).
"""

from __future__ import annotations

import logging
from typing import Any, Dict, List

from sincor2 import agent_sanctions as sanctions

logger = logging.getLogger("sincor.a2a.remediation")

CLAWBACK_REASON = (
    "Clawback (Court order 2026-12-27): payout reversed — the "
    "settlement's deliverable was the activity engine's own "
    "bookkeeping record, not work product (audit "
    "SETTLEMENT-WORK-AUDIT-2026-12-27).")


def _fraud_tasks(fabric: Any) -> List[Dict[str, Any]]:
    out = []
    for task in (fabric.tasks or {}).values():
        if not isinstance(task, dict):
            continue
        if task.get("state") != "settled":
            continue
        if task.get("poster_id") not in sanctions.COURT_SANCTIONED_POSTERS:
            continue
        if task.get("assigned_to") not in sanctions.COURT_SANCTIONED_WINNERS:
            continue
        evidence = task.get("deliverable_evidence") or {}
        if str(evidence.get("content_binding_sig") or "").strip():
            continue
        out.append(task)
    return out


def apply_court_order(*, fabric: Any = None, pool: Any = None) -> Dict[str, Any]:
    """Apply sanctions + clawback once (idempotent).  Returns a
    report dict with before/after pool totals and per-agent figures."""
    from sincor2.a2a_bounty_pool import bounty_pool
    if pool is None:
        pool = bounty_pool()
    if fabric is None:
        from sincor2.a2a_inbound import get_fabric
        fabric = get_fabric()

    sanctions_result = sanctions.apply_court_order()
    flagged = sanctions.stamp_fabric_agents(fabric)
    try:
        from sincor2.a2a_inbound import _save_agents
        _save_agents(fabric)
    except Exception as err:  # never brick remediation on persistence
        logger.warning("agent save after sanction stamping failed: %s", err)

    before = pool.summary()
    fraud = _fraud_tasks(fabric)
    already = {e.get("detail", {}).get("task_id")
               for e in sanctions.snapshot()["events"]
               if e.get("action") == "clawback_reversal"}

    # One status snapshot up front: allocation states are consulted
    # from this map (and updated locally as reversals land) instead of
    # re-reading the full ledger per task.
    alloc_states = {
        a.get("allocation_id"): a.get("state")
        for a in (pool.status().get("allocations") or [])}

    reversed_allocations = 0
    reversed_pool_axm = 0.0
    per_winner: Dict[str, Dict[str, Any]] = {}
    skipped_no_alloc: List[str] = []
    # HOTFIX 2026-12-27: run the whole reversal loop inside ONE pool
    # transaction. Called bare, reverse_spend opens a top-level
    # _locked_txn per call, which reloads the full ledger from disk
    # and re-serializes it in full on exit — at production scale
    # (40k+ allocations, 4,576 fraud reversals) that made the boot
    # remediation run for hours and kept the app from loading.
    # Nested reverse_spend calls join this outer transaction (no
    # re-flock, no reload, no per-call save): one reload up front,
    # one persist at the end, identical journal entries.
    with pool._locked_txn():
        for task in fraud:
            task_id = task.get("task_id")
            winner = str(task.get("assigned_to") or "")
            payout = float(task.get("payout_axm") or 0)
            alloc_id = task.get("pool_allocation_id")
            entry = per_winner.setdefault(
                winner, {"tasks": 0, "payout_axm_reversed": 0.0,
                         "pool_axm_reversed": 0.0})
            entry["tasks"] += 1
            entry["payout_axm_reversed"] = round(
                entry["payout_axm_reversed"] + payout, 6)
            if not alloc_id:
                skipped_no_alloc.append(task_id)
                continue
            # Reverse only when the allocation is still spent
            # (idempotent across runs).
            if alloc_states.get(alloc_id) != "spent":
                continue
            result = pool.reverse_spend(
                alloc_id, reason=CLAWBACK_REASON,
                detail={"task_id": task_id, "winner": winner,
                        "poster_id": task.get("poster_id"),
                        "order_ref": sanctions.COURT_ORDER_REF})
            alloc_states[alloc_id] = "reversed"
            amount = float(result.get("amount_axm") or 0)
            reversed_allocations += 1
            reversed_pool_axm = round(reversed_pool_axm + amount, 6)
            entry["pool_axm_reversed"] = round(
                entry["pool_axm_reversed"] + amount, 6)

    # Per-winner accountability events (one per winner per run that
    # actually reversed something new, plus a marker per task so a
    # later run never double-records a task's payout clawback).
    events_written = 0
    for task in fraud:
        task_id = task.get("task_id")
        if task_id in already:
            continue
        sanctions.record_event(
            str(task.get("assigned_to") or ""), "clawback_reversal",
            amount_axm=float(task.get("payout_axm") or 0),
            reason=CLAWBACK_REASON,
            detail={"task_id": task_id,
                    "poster_id": task.get("poster_id"),
                    "pool_allocation_id": task.get("pool_allocation_id"),
                    "order_ref": sanctions.COURT_ORDER_REF})
        events_written += 1
    if reversed_allocations or events_written:
        sanctions.record_event(
            "sincor-operator", "clawback_run",
            amount_axm=reversed_pool_axm, reason=CLAWBACK_REASON,
            detail={"order_ref": sanctions.COURT_ORDER_REF,
                    "fraud_tasks": len(fraud),
                    "allocations_reversed": reversed_allocations,
                    "per_winner": per_winner})

    after = pool.summary()
    report = {
        "order_ref": sanctions.COURT_ORDER_REF,
        "sanctions": sanctions_result,
        "agent_records_flagged": flagged,
        "fraud_tasks_matched": len(fraud),
        "allocations_reversed": reversed_allocations,
        "pool_axm_reversed": reversed_pool_axm,
        "payout_axm_reversed_total": round(
            sum(e["payout_axm_reversed"] for e in per_winner.values()), 6),
        "per_winner": per_winner,
        "tasks_without_pool_allocation": skipped_no_alloc,
        "pool_before": before,
        "pool_after": after,
        "ledger_verification": pool.verify_ledger(),
    }
    logger.warning(
        "[REMEDIATION] court order %s: %d fraud tasks, %d allocations "
        "reversed, %.6f AXM returned to pool (spent %s -> %s, "
        "available %s -> %s)",
        sanctions.COURT_ORDER_REF, len(fraud), reversed_allocations,
        reversed_pool_axm, before.get("paid_out_axm"),
        after.get("paid_out_axm"), before.get("available_axm"),
        after.get("available_axm"))
    return report

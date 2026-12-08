"""x402 settlement-proof lookup — paid resource for the trust-data API.

    GET /api/x402/settlements/proof?task_id=|settlement_id=
                                              $0.02 USDC on Base

Returns the marketplace's own record for one task's settlement:
poster, winning agent, winning bid, payout, settlement timestamp and
payout broadcast state — read from the SAME store the A2A pool/task
endpoints serve, the in-process ``Fabric`` singleton
(``sincor2.a2a_inbound.get_fabric().tasks``), whose records the
settlement path in ``sincor2.a2a_inbound_market`` writes.

Field mapping (response field <- task record field, verbatim):

- ``poster``          <- ``poster_id``
- ``winner``          <- ``assigned_to`` (the assigned winning agent)
- ``winning_bid_axm`` <- ``winning_bid_axm``
- ``bounty_axm``      <- ``bounty_axm``
- ``payout_axm``      <- ``payout_axm`` (set only at settlement)
- ``settled_at``      <- ``settled_at`` (ms epoch, set only at
  settlement; the raw store value is returned, labelled
  ``settled_at_ms``)
- ``proof_id``        <- ``proof_id``
- ``payout_tx``       <- ``payout_tx`` — present ONLY when the payout
  actually broadcast; a staged payout carries
  ``payout_staged_digest`` instead and ``payout_broadcast`` is false.
  A digest is never presented as a transaction hash.
- ``status``          <- ``state`` (the store's own state string)

Honesty contract:

- Unknown id -> 404, never charged. A task that exists but has not
  settled is real data: 200 with ``settled: false`` and its actual
  state; no settlement fields are fabricated for it.
- ``settlement_id`` is matched against the task's ``proof_id`` (the
  settlement-stage record id the store records on the task). There
  is no separate settlement-id namespace in the store; the response
  says which key matched (``matched_by``).
- The platform fee is NOT on the task record (fee obligations are
  booked by the settle->fee bridge in its own ledger), so no fee
  field is returned rather than an invented one.

Deployment note: the Fabric is a process-local singleton; this
endpoint reads it in-process, which matches production wiring —
``sincor2.mvp_app`` attaches both the A2A marketplace routes and
this trust API to the same Flask app/process. A deployment that
split them across processes would need a shared store first; the
endpoint would answer 404 (never fabricate) until then.

Payment is NOT handled here: the route in
``sincor2.x402_trust_api`` wraps this serve function in the standard
facilitator flow (charge only when the answer is ready).
"""

from __future__ import annotations

from typing import Any, Dict, Optional, Tuple

RESOURCE_ID = "settlement-proof"


def _lookup(task_id: str, settlement_id: str):
    """Return (task_dict, matched_by) or (None, None)."""
    from sincor2.a2a_inbound import get_fabric

    fabric = get_fabric()
    with fabric.lock:
        if task_id:
            task = fabric.tasks.get(task_id)
            if task is not None:
                return dict(task), "task_id"
            return None, None
        for task in fabric.tasks.values():
            if settlement_id and task.get("proof_id") == settlement_id:
                return dict(task), "proof_id"
        return None, None


def serve_settlement_proof(
    payload: Optional[Dict[str, Any]],
) -> Tuple[int, Dict[str, Any]]:
    """Serve-path handler for the paid settlement-proof resource."""
    payload = payload or {}
    task_id = str(payload.get("task_id") or "").strip()
    settlement_id = str(payload.get("settlement_id") or "").strip()
    if not task_id and not settlement_id:
        return 400, {
            "ok": False,
            "error": "task_id_or_settlement_id_required",
            "resource": RESOURCE_ID,
        }
    try:
        task, matched_by = _lookup(task_id, settlement_id)
    except Exception:
        return 503, {
            "ok": False,
            "error": "task_store_unavailable",
            "resource": RESOURCE_ID,
        }
    if task is None:
        return 404, {
            "ok": False,
            "error": "settlement_not_found" if settlement_id
                     else "task_not_found",
            "detail": "no task record under that id in the "
                      "marketplace store; nothing charged",
            "resource": RESOURCE_ID,
        }

    state = task.get("state")
    settled = state == "settled"
    body: Dict[str, Any] = {
        "ok": True,
        "resource": RESOURCE_ID,
        "task_id": task.get("task_id"),
        "matched_by": matched_by,
        "settled": settled,
        "status": state,
        "poster": task.get("poster_id"),
        "winner": task.get("assigned_to"),
        "skill": task.get("skill"),
        "bounty_axm": task.get("bounty_axm"),
        "winning_bid_axm": task.get("winning_bid_axm"),
        "amount_unit": "AXM",
        "created_at_ms": task.get("created_at"),
    }
    if settled:
        body.update({
            "payout_axm": task.get("payout_axm"),
            "settled_at_ms": task.get("settled_at"),
            "proof_id": task.get("proof_id"),
            "payout_broadcast": bool(task.get("payout_tx")),
            "payout_tx": task.get("payout_tx"),
            "payout_staged_digest": task.get("payout_staged_digest"),
        })
    else:
        body["note"] = (
            "task exists but has not settled; settlement fields are "
            "absent because the store has not recorded them")
    return 200, body

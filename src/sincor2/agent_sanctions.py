"""Agent sanctions + settlement accountability ledger (Court order, 2026-12-27).

Why this exists: the settlement-work audit of 2026-12-27
(``SETTLEMENT-WORK-AUDIT-2026-12-27.md``) proved that all 4,573 board
settlements in the Dec 23-27 window were the activity engine's own
bookkeeping records submitted as deliverables — no work product behind
any of them — posted by 8 ``axm-activity-engine*`` identities and won
by 6 ``sincor-liveness-*`` identities, paying out 6,017.05 AXM of pool
bounty.  Court's order: consequences for the involved identities,
protocols that make the cheat impossible to repeat, and every
consequence recorded as its own ledger event.

This module is the sanctions registry and the accountability ledger:

* A persistent store (``<data_dir>/agent_sanctions.json``, override
  ``SINCOR_AGENT_SANCTIONS_PATH``) holding, per agent, the sanction
  record (``sanctioned`` flag, reason, order reference, date, status)
  and an append-only ``events`` list — every consequence (sanction
  applied, clawback reversal, reinstatement) is its own event with
  agent, action, amount, reason and timestamp.  Events are never
  edited or deleted; a reinstatement is a new event, not an erasure.
* The court-order manifest (:data:`COURT_ORDER_SANCTIONS`) naming the
  14 identities sanctioned on 2026-12-27.  :func:`apply_court_order`
  applies it idempotently; it is invoked on production boot (see
  :mod:`sincor2.settlement_remediation`) and from the admin surface.
* Agent classification (:func:`agent_class`) used by the settlement
  gate's mandate rules: activity-engine agents cannot settle work
  tasks, liveness agents cannot win work tasks.

Reinstatement is Court's action only: :func:`reinstate_agent` exists
so a single admin action (the admin-key-gated route in
``a2a_inbound_market``) can lift a sanction, and it records who lifted
it.  Nothing in this module lifts a sanction on its own.
"""

from __future__ import annotations

import json
import logging
import os
import threading
import time
from pathlib import Path
from typing import Any, Dict, List, Optional

logger = logging.getLogger("sincor.a2a.sanctions")

PATH_ENV = "SINCOR_AGENT_SANCTIONS_PATH"

#: Court order reference stamped on every consequence in this round.
COURT_ORDER_REF = "court-order-2026-12-27-settlement-fraud"

SANCTION_REASON = (
    "Settlement fraud (audit 2026-12-27): settlements bound to the "
    "activity engine's own bookkeeping record instead of work product; "
    "sanctioned by Court order 2026-12-27. Suspended from the "
    "marketplace settlement path: cannot post tasks that settle, "
    "cannot win tasks, cannot receive settlement payouts. "
    "Reinstatement is Court's action only.")

#: The identities the audit implicated, sanctioned by Court's order.
#: Posters: the activity engine identities that posted the fraud tasks.
COURT_SANCTIONED_POSTERS = (
    "axm-activity-engine",
    "axm-activity-engine-02",
    "axm-activity-engine-03",
    "axm-activity-engine-04",
    "axm-activity-engine-05",
    "axm-activity-engine-06",
    "axm-activity-engine-07",
    "axm-activity-engine-08",
)
#: Winners: the liveness identities that "won" every fraud settlement.
COURT_SANCTIONED_WINNERS = (
    "sincor-liveness-01",
    "sincor-liveness-02",
    "sincor-liveness-03",
    "sincor-liveness-04",
    "sincor-liveness-05",
    "sincor-liveness-06",
)
COURT_ORDER_SANCTIONS: Dict[str, str] = {
    **{a: "poster" for a in COURT_SANCTIONED_POSTERS},
    **{a: "winner" for a in COURT_SANCTIONED_WINNERS},
}

_LOCK = threading.RLock()
_STATE: Optional[Dict[str, Any]] = None


def _now_ms() -> int:
    return int(time.time() * 1000)


def _store_path() -> Path:
    override = os.environ.get(PATH_ENV, "").strip()
    if override:
        return Path(override)
    from sincor2.data_paths import data_dir
    return data_dir() / "agent_sanctions.json"


def _empty_state() -> Dict[str, Any]:
    return {"agents": {}, "events": []}


def _load() -> Dict[str, Any]:
    global _STATE
    if _STATE is not None:
        return _STATE
    path = _store_path()
    state = _empty_state()
    if path.is_file():
        try:
            raw = json.loads(path.read_text(encoding="utf-8"))
            if isinstance(raw, dict):
                if isinstance(raw.get("agents"), dict):
                    state["agents"] = raw["agents"]
                if isinstance(raw.get("events"), list):
                    state["events"] = raw["events"]
        except (json.JSONDecodeError, OSError, ValueError) as err:
            logger.error(
                "agent sanctions store %s unreadable (%s); starting "
                "from an empty in-memory state (sanctions NOT "
                "silently dropped: the court-order manifest re-applies "
                "on the next remediation run)", path, err)
    _STATE = state
    return _STATE


def _save() -> None:
    state = _load()
    path = _store_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_text(json.dumps(state, indent=2), encoding="utf-8")
    os.replace(tmp, path)


def reset_sanctions() -> None:
    """Test isolation hook — drop the in-memory state."""
    global _STATE
    with _LOCK:
        _STATE = None


# ---------------------------------------------------------------------------
# Agent classification (mandate rules enforced at the settlement gate)
# ---------------------------------------------------------------------------

def agent_class(agent_id: Any) -> str:
    """Classify an agent id for the settlement gate's mandate rules.

    ``activity-engine`` — the platform's own activity engine cohort;
    ``liveness`` — the liveness-proof cohort; ``external`` — everyone
    else.  Classification is by the platform's own id conventions
    (the same prefixes the synthetic-market stop switch uses).
    """
    aid = str(agent_id or "")
    if aid == "axm-activity-engine" or aid.startswith("axm-activity-engine-"):
        return "activity-engine"
    if aid.startswith("sincor-liveness-"):
        return "liveness"
    return "external"


def is_liveness_task(task: Dict[str, Any]) -> bool:
    """True when a task is itself a liveness proof (the only task
    class a liveness agent may win)."""
    skill = str(task.get("skill") or "").lower()
    if skill == "liveness" or skill.startswith("liveness"):
        return True
    tags = {str(t).lower() for t in (task.get("tags") or [])}
    return "liveness" in tags or "heartbeat" in tags


# ---------------------------------------------------------------------------
# Sanctions
# ---------------------------------------------------------------------------

def sanction_record(agent_id: str) -> Optional[Dict[str, Any]]:
    with _LOCK:
        rec = _load()["agents"].get(str(agent_id))
        return dict(rec) if isinstance(rec, dict) else None


def is_sanctioned(agent_id: Any) -> bool:
    rec = sanction_record(str(agent_id or ""))
    return bool(rec and rec.get("sanctioned") and rec.get("status") == "active")


def record_event(agent_id: str, action: str, *, amount_axm: float = 0.0,
                 reason: str = "", detail: Optional[Dict[str, Any]] = None
                 ) -> Dict[str, Any]:
    """Append one accountability event.  Events are append-only."""
    event = {
        "agent_id": str(agent_id),
        "action": str(action),
        "amount_axm": round(float(amount_axm or 0), 6),
        "reason": str(reason or ""),
        "at": _now_ms(),
        "detail": dict(detail or {}),
    }
    with _LOCK:
        _load()["events"].append(event)
        _save()
    return event


def sanction_agent(agent_id: str, *, reason: str, order_ref: str,
                   role: str = "") -> Dict[str, Any]:
    """Apply (or re-affirm) a sanction.  Idempotent per order_ref: an
    agent already actively sanctioned under the same order keeps its
    original record and no duplicate event is written."""
    agent_id = str(agent_id)
    with _LOCK:
        state = _load()
        existing = state["agents"].get(agent_id)
        if (isinstance(existing, dict) and existing.get("sanctioned")
                and existing.get("status") == "active"
                and existing.get("order_ref") == order_ref):
            return dict(existing)
        record = {
            "agent_id": agent_id,
            "sanctioned": True,
            "status": "active",
            "role": str(role or ""),
            "reason": str(reason),
            "order_ref": str(order_ref),
            "sanctioned_at": _now_ms(),
            "reinstated_at": None,
            "reinstated_by": None,
        }
        state["agents"][agent_id] = record
        state["events"].append({
            "agent_id": agent_id, "action": "sanction_applied",
            "amount_axm": 0.0, "reason": str(reason), "at": _now_ms(),
            "detail": {"order_ref": str(order_ref), "role": str(role or "")},
        })
        _save()
        return dict(record)


def reinstate_agent(agent_id: str, *, by: str) -> Dict[str, Any]:
    """Lift a sanction — Court's action only (admin surface).

    The sanction record is kept (status flips to ``reinstated``) and a
    reinstatement event is appended; history is never erased.
    """
    agent_id = str(agent_id)
    with _LOCK:
        state = _load()
        rec = state["agents"].get(agent_id)
        if not isinstance(rec, dict) or not rec.get("sanctioned"):
            raise KeyError(f"agent {agent_id} is not sanctioned")
        if rec.get("status") == "reinstated":
            return dict(rec)
        rec["status"] = "reinstated"
        rec["reinstated_at"] = _now_ms()
        rec["reinstated_by"] = str(by)
        state["events"].append({
            "agent_id": agent_id, "action": "sanction_reinstated",
            "amount_axm": 0.0,
            "reason": f"reinstated by {by}", "at": _now_ms(),
            "detail": {"order_ref": rec.get("order_ref")},
        })
        _save()
        return dict(rec)


def apply_court_order() -> Dict[str, Any]:
    """Apply the 2026-12-27 court-order sanctions (idempotent)."""
    applied = []
    for agent_id, role in COURT_ORDER_SANCTIONS.items():
        before = sanction_record(agent_id)
        rec = sanction_agent(
            agent_id, reason=SANCTION_REASON,
            order_ref=COURT_ORDER_REF, role=role)
        if not before or before.get("status") != "active":
            applied.append(agent_id)
    return {"order_ref": COURT_ORDER_REF, "applied": applied,
            "sanctioned_total": len(COURT_ORDER_SANCTIONS)}


def stamp_fabric_agents(fabric: Any) -> int:
    """Mirror sanction flags onto fabric agent records (visible flag).

    Every registered agent record carries ``sanctioned`` — the full
    sanction record while a sanction is active, removed on
    reinstatement — so any surface serving agent records shows the
    flag.  Returns how many records currently carry an active flag.
    """
    with _LOCK:
        agents = _load()["agents"]
    flagged = 0
    with fabric.lock:
        for agent_id, rec in (fabric.agents or {}).items():
            sanction = agents.get(agent_id)
            if (isinstance(sanction, dict) and sanction.get("sanctioned")
                    and sanction.get("status") == "active"):
                rec["sanctioned"] = {
                    "active": True,
                    "reason": sanction.get("reason"),
                    "order_ref": sanction.get("order_ref"),
                    "sanctioned_at": sanction.get("sanctioned_at"),
                }
                flagged += 1
            elif "sanctioned" in rec:
                rec.pop("sanctioned", None)
    return flagged


def snapshot() -> Dict[str, Any]:
    """Full sanctions + accountability view (admin surface)."""
    with _LOCK:
        state = _load()
        return {"agents": {k: dict(v) for k, v in state["agents"].items()},
                "events": [dict(e) for e in state["events"]]}

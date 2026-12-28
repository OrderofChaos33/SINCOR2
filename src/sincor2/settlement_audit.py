"""Standing random deep-audit queue for new settlements.

Settlement accountability (Court order, 2026-12-27): the Dec 23-27
fraud ran for ~4.7 days and 4,573 settlements before anyone looked at
a deliverable.  A gate alone is not enough — a standing sample of new
settlements is flagged for full content review so a human (or a later
audit pass) actually opens the deliverable behind a sample of
settlements, forever, not just after a scandal.

Sampling: deterministic on the task id — a settlement is flagged when
``int(sha256(task_id), 16) % N == 0`` with ``N`` configurable via
``SINCOR_SETTLEMENT_AUDIT_SAMPLE_N`` (default 20, i.e. 1 in 20).
Deterministic (rather than RNG) so the flag is reproducible from the
record alone: anyone can recompute whether a given settlement should
have been flagged.  ``N <= 1`` flags every settlement; ``N = 0``
disables sampling (not recommended — the queue is the tripwire).

Storage: append-only JSON queue at
``<data_dir>/settlement_audit_queue.json`` (override
``SINCOR_SETTLEMENT_AUDIT_PATH``).  Entries are never removed by code;
a review marks an entry reviewed with a verdict, appended as fields
on the same entry by the admin surface.
"""

from __future__ import annotations

import hashlib
import json
import logging
import os
import threading
import time
from pathlib import Path
from typing import Any, Dict, List, Optional

logger = logging.getLogger("sincor.a2a.settlement_audit")

PATH_ENV = "SINCOR_SETTLEMENT_AUDIT_PATH"
SAMPLE_N_ENV = "SINCOR_SETTLEMENT_AUDIT_SAMPLE_N"
DEFAULT_SAMPLE_N = 20

_LOCK = threading.RLock()
_ENTRIES: Optional[List[Dict[str, Any]]] = None


def _now_ms() -> int:
    return int(time.time() * 1000)


def _store_path() -> Path:
    override = os.environ.get(PATH_ENV, "").strip()
    if override:
        return Path(override)
    from sincor2.data_paths import data_dir
    return data_dir() / "settlement_audit_queue.json"


def sample_n() -> int:
    try:
        return int(os.environ.get(SAMPLE_N_ENV, "") or DEFAULT_SAMPLE_N)
    except (TypeError, ValueError):
        return DEFAULT_SAMPLE_N


def audit_bucket(task_id: str, n: Optional[int] = None) -> int:
    """The sampling bucket for a task id (reproducible from the id)."""
    n = sample_n() if n is None else n
    if n <= 0:
        return -1
    digest = hashlib.sha256(str(task_id).encode("utf-8")).hexdigest()
    return int(digest, 16) % n


def should_flag(task_id: str, n: Optional[int] = None) -> bool:
    n = sample_n() if n is None else n
    if n <= 0:
        return False
    if n == 1:
        return True
    return audit_bucket(task_id, n) == 0


def _load() -> List[Dict[str, Any]]:
    global _ENTRIES
    if _ENTRIES is not None:
        return _ENTRIES
    path = _store_path()
    entries: List[Dict[str, Any]] = []
    if path.is_file():
        try:
            raw = json.loads(path.read_text(encoding="utf-8"))
            if isinstance(raw, list):
                entries = [e for e in raw if isinstance(e, dict)]
        except (json.JSONDecodeError, OSError, ValueError) as err:
            logger.error("settlement audit queue %s unreadable (%s)",
                         path, err)
    _ENTRIES = entries
    return _ENTRIES


def _save() -> None:
    path = _store_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_text(json.dumps(_load(), indent=2), encoding="utf-8")
    os.replace(tmp, path)


def reset_audit_queue() -> None:
    """Test isolation hook — drop the in-memory queue."""
    global _ENTRIES
    with _LOCK:
        _ENTRIES = None


def flag_for_review(*, task_id: str, agent_id: str, poster_id: Any,
                    deliverable_hash: str, payout_axm: float,
                    sample_n_used: Optional[int] = None) -> Dict[str, Any]:
    """Append a settlement to the deep-audit queue (idempotent per
    task: a task settles once, so a duplicate flag is a bug — return
    the existing entry instead of duplicating)."""
    with _LOCK:
        entries = _load()
        for entry in entries:
            if entry.get("task_id") == task_id:
                return dict(entry)
        entry = {
            "task_id": str(task_id),
            "agent_id": str(agent_id),
            "poster_id": str(poster_id or ""),
            "deliverable_hash": str(deliverable_hash),
            "payout_axm": round(float(payout_axm or 0), 6),
            "sample_n": (sample_n() if sample_n_used is None
                         else sample_n_used),
            "flagged_at": _now_ms(),
            "status": "pending_review",
            "verdict": None,
            "reviewed_at": None,
        }
        entries.append(entry)
        _save()
        return dict(entry)


def maybe_flag_settlement(*, task_id: str, agent_id: str, poster_id: Any,
                          deliverable_hash: str,
                          payout_axm: float) -> Optional[Dict[str, Any]]:
    """Flag a fresh settlement when its sample bucket hits.

    Returns the queue entry when flagged, else None.  Never raises:
    the audit queue is a tripwire, not a settlement dependency — the
    caller logs failures loudly instead.
    """
    if not should_flag(task_id):
        return None
    return flag_for_review(
        task_id=task_id, agent_id=agent_id, poster_id=poster_id,
        deliverable_hash=deliverable_hash, payout_axm=payout_axm)


def queue_snapshot() -> Dict[str, Any]:
    with _LOCK:
        entries = [dict(e) for e in _load()]
    return {"sample_n": sample_n(), "count": len(entries),
            "pending": sum(1 for e in entries
                           if e.get("status") == "pending_review"),
            "entries": entries}

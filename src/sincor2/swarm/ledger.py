"""Append-only execution ledger.

One JSON object per line, never edited, never reordered, never rewritten.
State is a *fold* over the log — so the answer to "what is done?" is a fact
about the file, not an opinion held by whoever wrote the last status doc.

Event kinds
-----------
``started``        a runner or agent claimed the task
``attempt_failed`` the acceptance command ran and exited non-zero
``closed``         acceptance passed (or a human attested with evidence)
``blocked``        needs a decision that code cannot make (price, legal, key)
``published``      mirrored to the marketplace board as an auction
``unpublished``    withdrawn from the board

A task is *in flight* when its latest ``started`` has no terminal event and
the claim is younger than ``stale_after_minutes``. Stale claims are reported
by :meth:`EventLedger.fold` so a crashed runner cannot wedge the queue
forever.
"""
from __future__ import annotations

import json
import os
import time
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional

TERMINAL = ("closed", "blocked")
KNOWN_EVENTS = ("started", "attempt_failed", "closed", "blocked", "published", "unpublished")


class LedgerError(RuntimeError):
    pass


def utc_now() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def default_ledger_path() -> Path:
    override = os.environ.get("SINCOR_SWARM_LEDGER")
    if override:
        return Path(override)
    return Path.cwd() / "state" / "swarm" / "events.jsonl"


@dataclass
class TaskState:
    key: str
    status: str = "open"           # open | closed | blocked
    attempts: int = 0
    in_flight: bool = False
    stale_claim: bool = False
    started_at: Optional[float] = None
    evidence: Optional[str] = None
    note: Optional[str] = None
    published_task_id: Optional[str] = None
    closed_at: Optional[str] = None

    def to_dict(self) -> Dict[str, Any]:
        return dict(self.__dict__)


@dataclass
class FoldResult:
    tasks: Dict[str, TaskState] = field(default_factory=dict)
    events: int = 0

    def closed(self) -> List[str]:
        return sorted(k for k, v in self.tasks.items() if v.status == "closed")

    def blocked(self) -> List[str]:
        return sorted(k for k, v in self.tasks.items() if v.status == "blocked")

    def in_flight(self) -> List[str]:
        return sorted(k for k, v in self.tasks.items()
                      if v.in_flight and not v.stale_claim)

    def stale(self) -> List[str]:
        return sorted(k for k, v in self.tasks.items() if v.stale_claim)

    def state(self, key: str) -> TaskState:
        return self.tasks.setdefault(key, TaskState(key=key))


class EventLedger:
    """Append-only JSONL log with a foldable in-memory view."""

    def __init__(self, path: Optional[Path] = None, stale_after_minutes: float = 30.0):
        self.path = Path(path) if path else default_ledger_path()
        self.stale_after_seconds = float(stale_after_minutes) * 60.0

    # -- io ------------------------------------------------------------
    def append(self, event: str, task_key: str, *, actor: str = "runner",
               note: Optional[str] = None, evidence: Optional[str] = None,
               extra: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
        if event not in KNOWN_EVENTS:
            raise LedgerError(f"unknown event kind: {event}")
        if not task_key:
            raise LedgerError("task_key is required")
        row: Dict[str, Any] = {
            "ts": utc_now(),
            "epoch": round(time.time(), 3),
            "event": event,
            "task_key": task_key,
            "actor": actor,
        }
        if note:
            row["note"] = note
        if evidence:
            row["evidence"] = evidence
        if extra:
            row.update(extra)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with self.path.open("a", encoding="utf-8") as handle:
            handle.write(json.dumps(row, sort_keys=True) + "\n")
            handle.flush()
            os.fsync(handle.fileno())
        return row

    def rows(self) -> List[Dict[str, Any]]:
        if not self.path.exists():
            return []
        out: List[Dict[str, Any]] = []
        for lineno, line in enumerate(self.path.read_text(encoding="utf-8").splitlines(), 1):
            line = line.strip()
            if not line:
                continue
            try:
                out.append(json.loads(line))
            except json.JSONDecodeError as err:
                raise LedgerError(f"{self.path}:{lineno} is not valid JSON ({err})") from err
        return out

    # -- fold ----------------------------------------------------------
    def fold(self, now: Optional[float] = None) -> FoldResult:
        now = time.time() if now is None else now
        result = FoldResult()
        for row in self.rows():
            result.events += 1
            state = result.state(str(row.get("task_key") or ""))
            kind = row.get("event")
            if kind == "started":
                state.in_flight = True
                state.stale_claim = False
                state.started_at = float(row.get("epoch") or 0.0)
            elif kind == "attempt_failed":
                state.attempts += 1
                state.in_flight = False
                state.stale_claim = False
                state.started_at = None
                state.evidence = row.get("evidence")
            elif kind == "closed":
                state.status = "closed"
                state.in_flight = False
                state.stale_claim = False
                state.started_at = None
                state.evidence = row.get("evidence")
                state.note = row.get("note")
                state.closed_at = row.get("ts")
            elif kind == "blocked":
                state.status = "blocked"
                state.in_flight = False
                state.stale_claim = False
                state.started_at = None
                state.note = row.get("note")
            elif kind == "published":
                state.published_task_id = (row.get("extra") or {}).get("task_id") if isinstance(row.get("extra"), dict) else row.get("task_id")
            elif kind == "unpublished":
                state.published_task_id = None
        for state in result.tasks.values():
            if (state.in_flight and state.started_at is not None
                    and now - state.started_at > self.stale_after_seconds):
                state.stale_claim = True
        return result

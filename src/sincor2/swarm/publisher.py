"""Marketplace bridge: turn eligible catalog tasks into real sealed auctions.

This is the piece that makes the bounty pool pay for work that actually needs
doing instead of for first-party agents bidding on invented listings.

Safety properties
-----------------
* **Dry run is the default.** Posting allocates pool AXM, which is money;
  the caller must ask for ``--live`` explicitly.
* **One listing per task, forever.** ``seed_key`` is the task key, and the
  platform dedupes on it — re-running the publisher converges on the same
  auction instead of flooding the board.
* **Only eligible work is published.** Dependencies must be closed. A task
  whose prerequisites are unbuilt is not a bounty, it is a trap for whoever
  bids on it.
* **The acceptance criteria travel with the listing.** An agent that cannot
  see how its work will be judged will not bid, or will bid badly.
"""
from __future__ import annotations

import json
import urllib.error
import urllib.request
from dataclasses import dataclass
from typing import Any, Dict, List, Optional

from .catalog import Catalog, Task, load_catalog
from .ledger import EventLedger, FoldResult

DEFAULT_BOARD = "https://getsincor.com"
MAX_BOUNTY_AXM = 10000.0


@dataclass
class PublishResult:
    task_key: str
    outcome: str              # created | deduped | skipped | error
    task_id: Optional[str] = None
    status_code: Optional[int] = None
    detail: str = ""
    bounty_axm: float = 0.0

    def to_dict(self) -> Dict[str, Any]:
        return dict(self.__dict__)


def compose_listing(task: Task) -> Dict[str, Any]:
    """Build the A2A task-create payload for one catalog task."""
    bounty = min(max(float(task.bounty_axm or 0.0), 0.01), MAX_BOUNTY_AXM)
    body = (
        f"{task.description}\n\n"
        f"Product: {task.project_id} {task.project_name}\n"
        f"Phase: {task.phase} | Effort: {task.effort}\n"
        f"Catalog task: {task.key}\n"
        "Proof required: open a PR against OrderofChaos33/SINCOR2 with the deliverable "
        "and paste the test command and its output in the PR body. Settlement is "
        "released against that evidence — a claim without a commit and a passing "
        "command is not delivery."
    )
    return {
        "skill": task.key,
        "tags": list(task.tags) or ["defi", task.project_id.lower()],
        "bounty_axm": bounty,
        "sealed": True,
        "seed_key": task.key,
        "title": f"[{task.project_id}] {task.title}",
        "description": body,
    }


def _post(board: str, payload: Dict[str, Any], timeout: float = 30.0) -> tuple[int, Dict[str, Any]]:
    data = json.dumps(payload).encode("utf-8")
    request = urllib.request.Request(
        board.rstrip("/") + "/v1/a2a/tasks",
        data=data,
        headers={"Content-Type": "application/json", "Accept": "application/json"},
        method="POST",
    )
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            return response.status, json.loads(response.read().decode("utf-8") or "{}")
    except urllib.error.HTTPError as err:
        body = err.read().decode("utf-8", "replace")
        try:
            parsed = json.loads(body)
        except json.JSONDecodeError:
            parsed = {"error": body[:500]}
        return err.code, parsed


class Publisher:
    def __init__(self, catalog: Optional[Catalog] = None,
                 ledger: Optional[EventLedger] = None,
                 board: str = DEFAULT_BOARD):
        self.catalog = catalog or load_catalog()
        self.ledger = ledger or EventLedger()
        self.board = board

    def candidates(self, fold: Optional[FoldResult] = None,
                   limit: int = 0, project: Optional[str] = None) -> List[Task]:
        fold = fold or self.ledger.fold()
        eligible = self.catalog.eligible(
            closed=fold.closed(),
            in_flight=[k for k in fold.in_flight() if not fold.state(k).stale_claim],
            blocked=fold.blocked(),
        )
        published = {k for k, v in fold.tasks.items() if v.published_task_id}
        out = [t for t in eligible if t.key not in published]
        if project:
            out = [t for t in out if t.project_id == project]
        return out[:limit] if limit else out

    def publish(self, limit: int = 10, dry_run: bool = True,
                project: Optional[str] = None) -> List[PublishResult]:
        results: List[PublishResult] = []
        for task in self.candidates(limit=limit, project=project):
            payload = compose_listing(task)
            if dry_run:
                results.append(PublishResult(
                    task.key, "skipped",
                    detail=f"would post [{task.project_id}] {task.title}",
                    bounty_axm=payload["bounty_axm"]))
                continue
            status, body = _post(self.board, payload)
            if status in (200, 201):
                task_id = body.get("task_id")
                deduped = bool(body.get("_dedupe_hit")) or status == 200
                if task_id:
                    self.ledger.append("published", task.key, actor="publisher",
                                       extra={"task_id": task_id, "board": self.board},
                                       note=f"bounty {payload['bounty_axm']} AXM")
                results.append(PublishResult(
                    task.key, "deduped" if deduped else "created", task_id, status,
                    f"bounty={payload['bounty_axm']} AXM",
                    bounty_axm=payload["bounty_axm"]))
            else:
                results.append(PublishResult(task.key, "error", None, status,
                                             json.dumps(body)[:300],
                                             bounty_axm=payload["bounty_axm"]))
        return results

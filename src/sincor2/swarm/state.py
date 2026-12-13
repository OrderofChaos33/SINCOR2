"""Derived state: a pure fold over catalog + events.

No state is stored anywhere else. Given the same catalog, the same event log,
and the same `now`, the fold always produces the same state.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone

DEFAULT_STALE_AFTER = timedelta(minutes=30)

STATUSES = frozenset({"open", "claimed", "closed", "blocked"})


def parse_ts(value):
    """Parse an ISO 8601 timestamp into an aware datetime (or None)."""
    if value is None:
        return None
    if isinstance(value, datetime):
        return value
    text = str(value)
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    parsed = datetime.fromisoformat(text)
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed


@dataclass
class TaskState:
    task_key: str
    status: str = "open"
    owner: str | None = None
    claim_ts: datetime | None = None
    evidence: str | None = None
    via: str | None = None
    reason: str | None = None
    market_task_id: str | None = None
    published: bool = False
    history: list = field(default_factory=list)


def fold(catalog, events, now=None, stale_after=DEFAULT_STALE_AFTER):
    """Fold the event log into {task_key: TaskState} for every catalog task.

    Closed is terminal: once a task is closed, later events for it change
    nothing. `stale_after` is accepted for signature symmetry with
    is_startable; staleness is judged there, not in the fold, so the fold
    stays a pure function of the log.
    """
    if now is None:
        now = datetime.now(timezone.utc)
    states = {key: TaskState(task_key=key) for key in catalog.keys()}
    for event in events:
        key = event.get("task_key")
        state = states.get(key)
        if state is None:
            continue  # event for a task no longer in the catalog: ignore
        if state.status == "closed":
            continue  # closed is terminal
        etype = event.get("type")
        state.history.append(event)
        if etype == "claimed":
            state.status = "claimed"
            state.owner = event.get("owner")
            state.claim_ts = parse_ts(event.get("ts"))
        elif etype == "released":
            state.owner = None
            state.claim_ts = None
            if state.status == "claimed":
                state.status = "open"
        elif etype == "closed":
            state.status = "closed"
            state.evidence = event.get("evidence")
            state.via = event.get("via")
        elif etype == "blocked":
            state.status = "blocked"
            state.reason = event.get("reason")
        elif etype == "unblocked":
            state.reason = None
            state.status = "claimed" if state.claim_ts is not None else "open"
        elif etype == "published":
            state.published = True
            state.market_task_id = event.get("market_task_id")
        elif etype == "run":
            pass  # informational only; the outcome arrives as closed/released
    return states


def claim_is_fresh(state, now, stale_after=DEFAULT_STALE_AFTER):
    return state.claim_ts is not None and (now - state.claim_ts) < stale_after


def is_startable(catalog, states, task_key, now=None, stale_after=DEFAULT_STALE_AFTER):
    """A task is startable iff it is not closed, not blocked, has no fresh
    claim, and every task it depends on is closed."""
    if now is None:
        now = datetime.now(timezone.utc)
    state = states[task_key]
    if state.status in ("closed", "blocked"):
        return False
    if claim_is_fresh(state, now, stale_after):
        return False
    task = catalog.get(task_key)
    for dep in task.get("depends_on") or []:
        if states[dep].status != "closed":
            return False
    return True


def startable_keys(catalog, states, now=None, stale_after=DEFAULT_STALE_AFTER):
    return [
        key
        for key in catalog.keys()
        if is_startable(catalog, states, key, now=now, stale_after=stale_after)
    ]

"""Append-only event log for the swarm work queue.

Events live at <state_dir>/events.jsonl, one JSON object per line. The file is
only ever appended to: open in append mode, write one line, flush, fsync.
It is never rewritten or reordered.
"""

from __future__ import annotations

import fcntl
import json
import os
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path

EVENT_TYPES = frozenset(
    {"claimed", "released", "closed", "blocked", "unblocked", "run", "published"}
)

EVENTS_FILENAME = "events.jsonl"
LOCK_FILENAME = ".lock"


def utc_now_iso():
    return datetime.now(timezone.utc).isoformat()


def events_path(state_dir):
    return Path(state_dir) / EVENTS_FILENAME


def append_event(state_dir, event):
    """Append one event dict to the log. Adds 'ts' if the caller did not."""
    if event.get("type") not in EVENT_TYPES:
        raise ValueError(f"unknown event type: {event.get('type')!r}")
    if not event.get("task_key"):
        raise ValueError("event requires a task_key")
    record = dict(event)
    record.setdefault("ts", utc_now_iso())
    state_dir = Path(state_dir)
    state_dir.mkdir(parents=True, exist_ok=True)
    line = json.dumps(record, sort_keys=True) + "\n"
    with open(events_path(state_dir), "a", encoding="utf-8") as fh:
        fh.write(line)
        fh.flush()
        os.fsync(fh.fileno())
    return record


def read_events(state_dir):
    """All events in append order. Missing log means no events yet."""
    path = events_path(state_dir)
    if not path.exists():
        return []
    events = []
    with open(path, "r", encoding="utf-8") as fh:
        for line in fh:
            line = line.strip()
            if line:
                events.append(json.loads(line))
    return events


@contextmanager
def state_lock(state_dir):
    """Exclusive flock on <state_dir>/.lock for a read-fold-append section."""
    state_dir = Path(state_dir)
    state_dir.mkdir(parents=True, exist_ok=True)
    with open(state_dir / LOCK_FILENAME, "a+", encoding="utf-8") as fh:
        fcntl.flock(fh.fileno(), fcntl.LOCK_EX)
        try:
            yield
        finally:
            fcntl.flock(fh.fileno(), fcntl.LOCK_UN)

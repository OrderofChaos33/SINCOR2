"""Proof-verification records for the bounty payout gate (audit fix 3d).

Before this module, ``submit_proof`` staged a payout on a bare receipt
hash whose only check was its string format — the auditor's finding 3d:
no pre-payout proof audit, with the single-key adjudicator dispute as
the only recourse. The gate now works like this:

* A payout stages only when a verification record exists for the task.
* Work with a deterministic validator (content-bound dispute evidence:
  schema validation, receipt binding, deliverable hash recompute,
  content-binding signature) is verified inline and the record is
  written BEFORE staging — method ``deterministic_evidence``.
* Work without one (a bare receipt) is HELD — the payout is not staged
  — until an adjudicator/admin releases it, which writes the record —
  method ``adjudicator_signoff``.
* Legacy internal callers that stage through their own path
  (``ContractNet.complete_task``) emit a deterministic record from
  their own settlement state first — method ``legacy_state_check``.

Records are durable (SQLite in the app data dir) so the gate is
auditable after the fact: who/what verified this payout, by which
method, with which checks, and when.
"""

from __future__ import annotations

import json
import os
import sqlite3
import threading
import time
from typing import Any, Dict, List, Optional

METHOD_DETERMINISTIC_EVIDENCE = "deterministic_evidence"
METHOD_ADJUDICATOR_SIGNOFF = "adjudicator_signoff"
METHOD_LEGACY_STATE_CHECK = "legacy_state_check"

_LOCK = threading.Lock()
_SCHEMA = """
CREATE TABLE IF NOT EXISTS proof_verifications (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    task_id TEXT NOT NULL,
    agent_id TEXT NOT NULL DEFAULT '',
    method TEXT NOT NULL,
    passed INTEGER NOT NULL,
    checks TEXT NOT NULL DEFAULT '[]',
    details TEXT NOT NULL DEFAULT '{}',
    created_at REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_proof_verifications_task
    ON proof_verifications(task_id);
"""


def db_path() -> str:
    override = os.environ.get("SINCOR_PROOF_VERIFICATION_DB_PATH")
    if override:
        return override
    from sincor2 import data_paths

    return str(data_paths.data_dir() / "proof_verifications.db")


def _connect() -> sqlite3.Connection:
    path = db_path()
    parent = os.path.dirname(path)
    if parent:
        os.makedirs(parent, exist_ok=True)
    conn = sqlite3.connect(path, timeout=10.0)
    conn.row_factory = sqlite3.Row
    conn.executescript(_SCHEMA)
    return conn


def record_verification(
    task_id: str,
    agent_id: str,
    *,
    method: str,
    passed: bool,
    checks: Optional[List[str]] = None,
    details: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    """Append a verification record; returns the stored record."""
    record = {
        "task_id": str(task_id),
        "agent_id": str(agent_id or ""),
        "method": str(method),
        "passed": bool(passed),
        "checks": list(checks or []),
        "details": dict(details or {}),
        "created_at": time.time(),
    }
    with _LOCK:
        conn = _connect()
        try:
            cur = conn.execute(
                "INSERT INTO proof_verifications "
                "(task_id, agent_id, method, passed, checks, details, "
                "created_at) VALUES (?, ?, ?, ?, ?, ?, ?)",
                (record["task_id"], record["agent_id"], record["method"],
                 1 if record["passed"] else 0,
                 json.dumps(record["checks"]),
                 json.dumps(record["details"]), record["created_at"]),
            )
            conn.commit()
            record["id"] = cur.lastrowid
        finally:
            conn.close()
    return record


def get_verification(task_id: str) -> Optional[Dict[str, Any]]:
    """The latest PASSING verification record for a task, or None."""
    conn = _connect()
    try:
        row = conn.execute(
            "SELECT * FROM proof_verifications WHERE task_id = ? "
            "AND passed = 1 ORDER BY id DESC LIMIT 1",
            (str(task_id),),
        ).fetchone()
    finally:
        conn.close()
    if row is None:
        return None
    out = dict(row)
    out["passed"] = bool(out["passed"])
    out["checks"] = json.loads(out["checks"] or "[]")
    out["details"] = json.loads(out["details"] or "{}")
    return out


def list_verifications(task_id: str) -> List[Dict[str, Any]]:
    conn = _connect()
    try:
        rows = conn.execute(
            "SELECT * FROM proof_verifications WHERE task_id = ? "
            "ORDER BY id ASC",
            (str(task_id),),
        ).fetchall()
    finally:
        conn.close()
    out = []
    for row in rows:
        item = dict(row)
        item["passed"] = bool(item["passed"])
        item["checks"] = json.loads(item["checks"] or "[]")
        item["details"] = json.loads(item["details"] or "{}")
        out.append(item)
    return out

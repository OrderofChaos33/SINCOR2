"""Execution & Reliability Index data for Court's proof-of-work packet.

Read-only. Exposes aggregate counts and public 0x transaction hashes only:
no task bodies, no agent YAML, no emails, no keys (directive 2026-12-24,
Phase 1/2, Exposure Guardrail).

Sources:
* Postgres: latest board snapshot (tasks/bids/proofs), scheduler run
  ledger ``scheduler_job_runs`` (reliability).
* /data sqlite (whitelisted, opened ``mode=ro``): row counts per table and
  sampled ``0x`` 64-hex transaction hashes from columns named like
  ``tx_hash`` / ``transaction_hash``.
"""
from __future__ import annotations

import json
import os
import re
import sqlite3
import time
from collections import Counter
from datetime import datetime, timezone
from typing import Any, Dict, List

from sincor2 import ceo_dashboard as cd

WHITELIST_DBS = (
    "a2a_fabric_state.db", "a2a_idempotency.db", "a2a_reputation.db",
    "marketplace_checkpoints.db", "proof_verifications.db", "polyclaw.db",
    "orders.db", "revenue_pipeline.db", "comms_compliance.db", "billing.db",
)
TX_RE = re.compile(r"^0x[0-9a-fA-F]{64}$")
MAX_TX_PER_DB = 10


def _data_dir() -> str:
    return (os.environ.get("SINCOR_DATA_DIR") or "/data").strip()


def _sqlite_summary(path: str) -> Dict[str, Any]:
    out: Dict[str, Any] = {"db": os.path.basename(path), "rows": {}, "tx_hashes": []}
    try:
        conn = sqlite3.connect(f"file:{path}?mode=ro", uri=True, timeout=5)
    except sqlite3.Error as err:
        out["error"] = str(err)[:120]
        return out
    try:
        cur = conn.cursor()
        cur.execute("SELECT name FROM sqlite_master WHERE type='table'")
        tables = [r[0] for r in cur.fetchall()]
        for t in tables:
            try:
                cur.execute(f'SELECT COUNT(*) FROM "{t}"')
                n = cur.fetchone()[0]
            except sqlite3.Error:
                continue
            if n:
                out["rows"][t] = n
        for t in tables:
            try:
                cur.execute(f'PRAGMA table_info("{t}")')
                cols = [r[1] for r in cur.fetchall()]
            except sqlite3.Error:
                continue
            for col in cols:
                if not re.search(r"(^|_)(tx|transaction|receipt)_?hash$", col.lower()):
                    continue
                try:
                    cur.execute(f'SELECT "{col}" FROM "{t}" ORDER BY rowid DESC LIMIT 200')
                    for (v,) in cur.fetchall():
                        s = str(v or "")
                        if TX_RE.match(s) and s.lower() not in out["tx_hashes"]:
                            out["tx_hashes"].append(s.lower())
                except sqlite3.Error:
                    continue
                if len(out["tx_hashes"]) >= MAX_TX_PER_DB:
                    break
    finally:
        conn.close()
    return out


def _reliability(conn) -> Dict[str, Any]:
    out: Dict[str, Any] = {"runs_total": 0, "by_state": {}, "avg_seconds": None,
                           "jobs": {}, "window_days": None, "error": None}
    try:
        with conn.cursor() as cur:
            cur.execute("SELECT min(started_at), count(*) FROM scheduler_job_runs")
            first, total = cur.fetchone()
            out["runs_total"] = total or 0
            if first:
                out["window_days"] = round((datetime.now(timezone.utc) - first).days, 1)
            cur.execute("SELECT state, count(*), avg(extract(epoch from"
                        " (finished_at - started_at))) FROM scheduler_job_runs GROUP BY state")
            for st, n, avg_s in cur.fetchall():
                out["by_state"][st or "?"] = n
                if avg_s is not None and st == "ok":
                    out["avg_seconds"] = round(float(avg_s), 1)
            cur.execute("SELECT job_id, count(*), sum((state='ok')::int) FROM scheduler_job_runs"
                        " GROUP BY job_id ORDER BY 2 DESC")
            for job, n, ok in cur.fetchall():
                out["jobs"][job] = {"runs": n, "ok": ok or 0}
    except Exception as err:
        conn.rollback()
        out["error"] = str(err)[:160]
    return out


def _board(conn) -> Dict[str, Any]:
    out: Dict[str, Any] = {"error": None}
    try:
        with conn.cursor() as cur:
            cur.execute("SELECT saved_at, state FROM sincor_board_snapshots ORDER BY saved_at DESC LIMIT 1")
            row = cur.fetchone()
        if not row:
            out["error"] = "no snapshot"
            return out
        saved_at, raw = row
        state = json.loads(raw) if isinstance(raw, str) else raw
        now_ms = int(time.time() * 1000)
        m = cd._engine_metrics(state, now_ms)
        tasks = state.get("tasks") or []
        proofs = state.get("proofs") or []
        out.update({
            "snapshot_at": saved_at.astimezone(timezone.utc).isoformat(),
            "snapshot_age_minutes": round((now_ms - int(state.get("saved_at") or now_ms)) / 60000.0, 1),
            "tasks_in_snapshot": len(tasks),
            "tasks_by_state": dict(Counter(t.get("state") for t in tasks)),
            "bids_in_snapshot": len(state.get("bids") or []),
            "proofs_in_snapshot": len(proofs),
            "agents_in_snapshot": len({t.get("assigned_to") for t in tasks if t.get("assigned_to")}),
            "engine": m,
        })
        out["sample_receipt_hashes"] = [
            {"proof_id": p.get("proof_id"), "receipt_hash": p.get("receipt_hash")}
            for p in proofs[-5:] if str(p.get("receipt_hash", "")).startswith("0x")]
    except Exception as err:
        conn.rollback()
        out["error"] = str(err)[:160]
    return out


def _tests() -> Dict[str, int]:
    """Static test inventory (no runner in prod)."""
    root = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
    py = sol = 0
    for base, _dirs, files in os.walk(root):
        if any(s in base for s in ("/.git", "node_modules", "__pycache__")):
            continue
        for f in files:
            path = os.path.join(base, f)
            if f.endswith(".py") and ("test" in f or "/tests/" in path):
                try:
                    py += open(path, encoding="utf-8", errors="ignore").read().count("def test_")
                except OSError:
                    pass
            elif f.endswith(".t.sol"):
                try:
                    txt = open(path, encoding="utf-8", errors="ignore").read()
                    sol += len(re.findall(r"function\s+test\w*\(", txt))
                except OSError:
                    pass
    return {"pytest_functions": py, "foundry_test_functions": sol}


def collect_index() -> Dict[str, Any]:
    out: Dict[str, Any] = {"as_of": datetime.now(timezone.utc).isoformat(), "errors": []}
    try:
        import psycopg2

        conn = psycopg2.connect(cd._db_url(), connect_timeout=5)
        try:
            out["reliability"] = _reliability(conn)
            out["board"] = _board(conn)
        finally:
            conn.close()
    except Exception as err:
        out["errors"].append(f"postgres: {str(err)[:160]}")
    dbs: List[Dict[str, Any]] = []
    for name in WHITELIST_DBS:
        p = os.path.join(_data_dir(), name)
        if os.path.isfile(p):
            dbs.append(_sqlite_summary(p))
    out["sqlite"] = dbs
    out["tests"] = _tests()
    return out

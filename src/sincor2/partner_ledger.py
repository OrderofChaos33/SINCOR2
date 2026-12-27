"""Append-only partner-program ledger (accountability core).

Every partner-program fact that matters is an event in this ledger:
application received, each verification check and its result, approval,
each attributed sale, each split computed, each payout attempt and its
rail confirmation, each reversal, and each failure. The ledger is the
record Court asked for when he asked "does that include accountability,
and how":

* Hash-chained: every event stores the previous event's hash and its own
  SHA-256 over a canonical serialization, so any after-the-fact edit of
  an event breaks the chain and ``verify_chain()`` says so.
* Tail truncation is covered by an external anchor: every append also
  rewrites a small anchor file (event count + head hash) stored NEXT TO
  the database, and ``verify_chain()`` compares both. Honest limit: the
  anchor lives on the same filesystem, so an attacker who can rewrite
  both the database and the anchor undetectably is out of scope — the
  chain + anchor stop silent edits and deletions through or around the
  application, which is the threat this ledger is built for.
* Append-only in the database itself: SQLite triggers RAISE(ABORT) on
  UPDATE and DELETE against the events table, so no code path in this
  codebase can rewrite history even by accident.
* Nothing here moves money. Dispatch lives in
  :mod:`sincor2.partner_program`; this module only records.

Storage: one SQLite file beside the other money-adjacent ledgers
(``data_dir()/partner_program.db``), overridable with
``SINCOR_PARTNER_DB`` (tests use tmp files). The partner registry and
payout queue share the same file but are separate tables owned by
:mod:`sincor2.partner_program`; the EVENTS table is owned here.
"""
from __future__ import annotations

import hashlib
import json
import os
import sqlite3
import threading
import time
from pathlib import Path
from typing import Any, Dict, List, Optional

from sincor2.data_paths import data_dir

GENESIS_HASH = "0" * 64

# Event vocabulary (kept explicit so a reader can audit the ledger
# without reading the writer code).
EVENT_TYPES = frozenset({
    "application_received",
    "verification_check",
    "partner_approved",
    "partner_rejected",
    "partner_suspended",
    "referral_code_issued",
    "payout_profile_updated",
    "tax_form_recorded",
    "sale_attributed",
    "sale_attribution_failed",
    "split_computed",
    "payout_queued",
    "payout_attempted",
    "payout_submitted",
    "payout_confirmed",
    "payout_failed",
    "sale_reversed",
    "clawback_netted",
    "tax_threshold_flagged",
    "admin_note",
})

_SCHEMA = """
CREATE TABLE IF NOT EXISTS partner_events (
    seq INTEGER PRIMARY KEY AUTOINCREMENT,
    ts REAL NOT NULL,
    event_type TEXT NOT NULL,
    partner_id TEXT NOT NULL DEFAULT '',
    sale_ref TEXT NOT NULL DEFAULT '',
    payload TEXT NOT NULL DEFAULT '{}',
    prev_hash TEXT NOT NULL,
    record_hash TEXT NOT NULL UNIQUE
);
CREATE INDEX IF NOT EXISTS idx_partner_events_partner
    ON partner_events(partner_id, seq);
CREATE INDEX IF NOT EXISTS idx_partner_events_sale
    ON partner_events(sale_ref, seq);
CREATE TRIGGER IF NOT EXISTS partner_events_no_update
    BEFORE UPDATE ON partner_events
    BEGIN SELECT RAISE(ABORT, 'partner_events is append-only'); END;
CREATE TRIGGER IF NOT EXISTS partner_events_no_delete
    BEFORE DELETE ON partner_events
    BEGIN SELECT RAISE(ABORT, 'partner_events is append-only'); END;
"""

_lock = threading.Lock()


def ledger_db_path() -> Path:
    override = os.environ.get("SINCOR_PARTNER_DB", "").strip()
    if override:
        return Path(override)
    return data_dir() / "partner_program.db"


def _anchor_path(db_path: Optional[Path] = None) -> Path:
    path = db_path or ledger_db_path()
    return path.parent / (path.name + ".anchor.json")


def _write_anchor(count: int, head_hash: str,
                  db_path: Optional[Path] = None) -> None:
    anchor = _anchor_path(db_path)
    tmp = anchor.with_name(anchor.name + ".tmp")
    tmp.write_text(json.dumps({"count": count, "head_hash": head_hash}),
                   encoding="utf-8")
    os.replace(tmp, anchor)


def _read_anchor(db_path: Optional[Path] = None) -> Optional[Dict[str, Any]]:
    try:
        return json.loads(
            _anchor_path(db_path).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None


def _connect(db_path: Optional[Path] = None) -> sqlite3.Connection:
    path = db_path or ledger_db_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(path), timeout=30.0)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA busy_timeout=30000")
    conn.executescript(_SCHEMA)
    return conn


def _record_hash(prev_hash: str, ts: float, event_type: str,
                 partner_id: str, sale_ref: str, payload_json: str) -> str:
    h = hashlib.sha256()
    h.update(prev_hash.encode("ascii"))
    h.update(f"|{ts:.6f}|{event_type}|{partner_id}|{sale_ref}|".encode("utf-8"))
    h.update(payload_json.encode("utf-8"))
    return h.hexdigest()


def append_event(event_type: str, *, partner_id: str = "", sale_ref: str = "",
                 payload: Optional[Dict[str, Any]] = None,
                 db_path: Optional[Path] = None) -> Dict[str, Any]:
    """Append one event; returns the stored row (with seq + hashes)."""
    if event_type not in EVENT_TYPES:
        raise ValueError(f"unknown partner event type: {event_type!r}")
    payload_json = json.dumps(payload or {}, sort_keys=True,
                              separators=(",", ":"), default=str)
    ts = time.time()
    with _lock:
        conn = _connect(db_path)
        try:
            row = conn.execute(
                "SELECT record_hash FROM partner_events ORDER BY seq DESC LIMIT 1"
            ).fetchone()
            prev_hash = row["record_hash"] if row else GENESIS_HASH
            record_hash = _record_hash(prev_hash, ts, event_type,
                                       partner_id or "", sale_ref or "",
                                       payload_json)
            cur = conn.execute(
                "INSERT INTO partner_events"
                " (ts, event_type, partner_id, sale_ref, payload,"
                "  prev_hash, record_hash)"
                " VALUES (?, ?, ?, ?, ?, ?, ?)",
                (ts, event_type, partner_id or "", sale_ref or "",
                 payload_json, prev_hash, record_hash),
            )
            conn.commit()
            seq = cur.lastrowid
            count = conn.execute(
                "SELECT COUNT(*) AS n FROM partner_events").fetchone()["n"]
            _write_anchor(int(count), record_hash, db_path)
            return {
                "seq": seq, "ts": ts, "event_type": event_type,
                "partner_id": partner_id or "", "sale_ref": sale_ref or "",
                "payload": json.loads(payload_json),
                "prev_hash": prev_hash, "record_hash": record_hash,
            }
        finally:
            conn.close()


def list_events(*, partner_id: Optional[str] = None,
                sale_ref: Optional[str] = None, limit: int = 500,
                offset: int = 0,
                db_path: Optional[Path] = None) -> List[Dict[str, Any]]:
    conn = _connect(db_path)
    try:
        sql = "SELECT * FROM partner_events"
        clauses, params = [], []
        if partner_id is not None:
            clauses.append("partner_id = ?")
            params.append(partner_id)
        if sale_ref is not None:
            clauses.append("sale_ref = ?")
            params.append(sale_ref)
        if clauses:
            sql += " WHERE " + " AND ".join(clauses)
        sql += " ORDER BY seq ASC LIMIT ? OFFSET ?"
        params.append(max(1, min(int(limit), 5000)))
        params.append(max(0, int(offset)))
        out = []
        for row in conn.execute(sql, params):
            item = dict(row)
            item["payload"] = json.loads(item["payload"])
            out.append(item)
        return out
    finally:
        conn.close()


def list_all_events(*, partner_id: Optional[str] = None,
                    sale_ref: Optional[str] = None,
                    db_path: Optional[Path] = None) -> List[Dict[str, Any]]:
    """Every matching event, paged — no silent truncation."""
    out: List[Dict[str, Any]] = []
    offset = 0
    while True:
        page = list_events(partner_id=partner_id, sale_ref=sale_ref,
                           limit=5000, offset=offset, db_path=db_path)
        out.extend(page)
        if len(page) < 5000:
            return out
        offset += 5000


def verify_chain(db_path: Optional[Path] = None) -> bool:
    """Recompute every hash in order and check the external anchor.

    False on any tamper or gap: an edited event (hash mismatch), a
    deleted middle event (prev-hash break), a deleted tail (anchor
    count/head mismatch), or a missing anchor beside a non-empty chain.
    """
    conn = _connect(db_path)
    try:
        prev = GENESIS_HASH
        count = 0
        for row in conn.execute(
            "SELECT * FROM partner_events ORDER BY seq ASC"
        ):
            if row["prev_hash"] != prev:
                return False
            expect = _record_hash(
                row["prev_hash"], row["ts"], row["event_type"],
                row["partner_id"], row["sale_ref"], row["payload"],
            )
            if expect != row["record_hash"]:
                return False
            prev = row["record_hash"]
            count += 1
    finally:
        conn.close()
    anchor = _read_anchor(db_path)
    if count == 0:
        return anchor is None or int(anchor.get("count", 0)) == 0
    if anchor is None:
        return False
    return int(anchor.get("count", -1)) == count and \
        anchor.get("head_hash") == prev


def event_count(db_path: Optional[Path] = None) -> int:
    conn = _connect(db_path)
    try:
        return int(conn.execute(
            "SELECT COUNT(*) AS n FROM partner_events").fetchone()["n"])
    finally:
        conn.close()

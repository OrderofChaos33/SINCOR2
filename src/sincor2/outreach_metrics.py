"""Durable outreach telemetry: every cycle and every send, in Postgres.

The CEO app reads this to show the live funnel (leads -> contacted ->
replied -> paid) instead of a bare $0. Postgres when DATABASE_URL is set
(production), SQLite in the data dir otherwise (local/tests). Never
raises on the send path: a metrics failure must not stop an email.
"""
from __future__ import annotations

import json
import logging
import os
import sqlite3
import time
from typing import Any, Dict, List, Optional

logger = logging.getLogger("sincor.outreach.metrics")

PG_DDL = (
    "CREATE TABLE IF NOT EXISTS outreach_events ("
    " id BIGSERIAL PRIMARY KEY,"
    " at TIMESTAMPTZ NOT NULL DEFAULT now(),"
    " kind TEXT NOT NULL,"            # cycle | send | followup | reply | bounce | complaint | unsubscribe
    " lead_email TEXT,"
    " variant TEXT,"
    " detail TEXT,"
    " meta JSONB)")
PG_IDX = "CREATE INDEX IF NOT EXISTS outreach_events_at_kind ON outreach_events (at, kind)"
SQLITE_DDL = (
    "CREATE TABLE IF NOT EXISTS outreach_events ("
    " id INTEGER PRIMARY KEY AUTOINCREMENT, at REAL NOT NULL, kind TEXT NOT NULL,"
    " lead_email TEXT, variant TEXT, detail TEXT, meta TEXT)")


def _pg_url() -> str:
    url = (os.environ.get("DATABASE_URL") or "").strip()
    return url.replace("postgresql+psycopg2://", "postgresql://").replace(
        "postgres+psycopg2://", "postgresql://")


def _sqlite_path() -> str:
    try:
        from sincor2.data_paths import data_dir
        return str(data_dir() / "outreach_events.db")
    except Exception:
        return "outreach_events.db"


def record(kind: str, lead_email: Optional[str] = None, variant: Optional[str] = None,
           detail: str = "", meta: Optional[Dict[str, Any]] = None) -> bool:
    """Append one event. Returns True on write. Never raises."""
    url = _pg_url()
    try:
        if url:
            import psycopg2
            conn = psycopg2.connect(url, connect_timeout=5)
            try:
                with conn.cursor() as cur:
                    cur.execute(PG_DDL)
                    cur.execute(PG_IDX)
                    cur.execute(
                        "INSERT INTO outreach_events(kind,lead_email,variant,detail,meta)"
                        " VALUES(%s,%s,%s,%s,%s)",
                        (kind, lead_email, variant, detail[:500],
                         json.dumps(meta or {}, default=str)))
                conn.commit()
                return True
            finally:
                conn.close()
        conn = sqlite3.connect(_sqlite_path(), timeout=10)
        try:
            conn.execute(SQLITE_DDL)
            conn.execute(
                "INSERT INTO outreach_events(at,kind,lead_email,variant,detail,meta)"
                " VALUES(?,?,?,?,?,?)",
                (time.time(), kind, lead_email, variant, detail[:500],
                 json.dumps(meta or {}, default=str)))
            conn.commit()
            return True
        finally:
            conn.close()
    except Exception:
        logger.debug("[OUTREACH] metrics write skipped", exc_info=True)
        return False


def record_cycle(summary: Dict[str, Any]) -> bool:
    """Store one cycle summary row (used by the funnel and the app)."""
    meta = {k: summary.get(k) for k in ("leads_found", "sent", "followups", "variants",
                                        "category", "location", "source", "status")}
    return record("cycle", detail=f"{summary.get('sent', 0)} sent / "
                  f"{summary.get('leads_found', 0)} leads ({summary.get('category')})",
                  meta=meta)


def _query_rows(sql_pg: str, params: tuple = ()) -> List[tuple]:
    url = _pg_url()
    if url:
        import psycopg2
        conn = psycopg2.connect(url, connect_timeout=5)
        try:
            with conn.cursor() as cur:
                cur.execute(PG_DDL)
                cur.execute(sql_pg, params)
                return cur.fetchall()
        finally:
            conn.close()
    # Writes fall back to SQLite; the summary queries are Postgres-only
    # (date_trunc / FILTER), so the local fallback reports empty.
    return []


def summary() -> Dict[str, Any]:
    """Funnel numbers for the CEO app. Never raises; empty on failure."""
    out: Dict[str, Any] = {"ok": False, "sent_today": 0, "sent_7d": 0, "contacted_7d": 0,
                           "followups_7d": 0, "replies_7d": 0, "bounces_7d": 0,
                           "unsubscribes_7d": 0, "last_cycle_at": None, "last_cycle_sent": 0,
                           "positive_replies_7d": 0, "by_intent": {},
                           "variants": {}, "recent_cycles": []}
    try:
        rows = _query_rows(
            "SELECT kind, COUNT(*) FROM outreach_events"
            " WHERE at > now() - interval '7 days' GROUP BY kind")
        counts = {k: int(n) for k, n in rows}
        out.update({
            "sent_7d": counts.get("send", 0),
            "followups_7d": counts.get("followup", 0),
            "replies_7d": counts.get("reply", 0),
            "bounces_7d": counts.get("bounce", 0),
            "unsubscribes_7d": counts.get("unsubscribe", 0),
        })
        today = _query_rows(
            "SELECT COUNT(*) FROM outreach_events WHERE kind='send'"
            " AND at > date_trunc('day', now() AT TIME ZONE 'America/Chicago') AT TIME ZONE 'America/Chicago'")
        out["sent_today"] = int(today[0][0]) if today else 0
        contacted = _query_rows(
            "SELECT COUNT(DISTINCT lower(lead_email)) FROM outreach_events"
            " WHERE kind IN ('send','followup') AND lead_email IS NOT NULL"
            " AND at > now() - interval '7 days'")
        out["contacted_7d"] = int(contacted[0][0]) if contacted else 0
        var = _query_rows(
            "SELECT COALESCE(variant,'?'),"
            " COUNT(*) FILTER (WHERE kind IN ('send','followup')),"
            " COUNT(*) FILTER (WHERE kind='reply')"
            " FROM outreach_events WHERE at > now() - interval '7 days'"
            " GROUP BY 1 ORDER BY 1")
        out["variants"] = {v: {"sent": int(s), "replied": int(r)} for v, s, r in var}
        # Per-intent success metric (Heyyyyy 13:24: departments own a number).
        # Positive = they asked price, said they are interested, or asked to talk.
        intent = _query_rows(
            "SELECT COALESCE(NULLIF(detail,''),'?'), COUNT(*) FROM outreach_events"
            " WHERE kind='reply' AND at > now() - interval '7 days' GROUP BY 1")
        out["by_intent"] = {k: int(n) for k, n in intent}
        out["positive_replies_7d"] = sum(
            n for k, n in out["by_intent"].items()
            if k in ("interested", "pricing", "book_call", "security_detail", "refer_other"))
        last = _query_rows(
            "SELECT at, COALESCE((meta->>'sent')::int, 0), detail FROM outreach_events"
            " WHERE kind='cycle' ORDER BY at DESC LIMIT 6")
        if last:
            out["last_cycle_at"] = last[0][0].isoformat() if hasattr(last[0][0], "isoformat") else str(last[0][0])
            out["last_cycle_sent"] = int(last[0][1] or 0)
            out["recent_cycles"] = [
                {"at": a.isoformat() if hasattr(a, "isoformat") else str(a),
                 "sent": int(s or 0), "detail": d} for a, s, d in last]
        out["ok"] = True
    except Exception as err:
        out["error"] = str(err)[:160]
        logger.debug("[OUTREACH] metrics summary failed", exc_info=True)
    return out

"""Sales memory tiers for the outreach engine (Court directive 2026-12-24).

Pattern taken from the Heyyyy agent-factory talk (benchmark memo
/home/ubuntu/audit/BENCHMARK_HEYYYY_MEMO.md): agents get better when they
keep three kinds of memory. SINCOR already has tier 1 (FACT_CATALOG:
offers, prices, voice rules, verified numbers). This module adds:

  * LOGBOOK   - every touch, reply, outcome per lead (``lead_log``)
  * LESSONS   - short rules learned from replies/wins/losses (``lessons``),
                ranked by weight and fed into copy prompts

plus subject-line VARIANT assignment (A/B/C, stable per lead) so reply
rate can pick winners instead of opinion.

SQLite under the shared data dir: ``sales_lessons.db``.
"""

from __future__ import annotations

import hashlib
import logging
import sqlite3
import time
from typing import Dict, List, Optional

from sincor2.data_paths import data_dir

logger = logging.getLogger("sincor2.sales_lessons")

VARIANTS = ("A", "B", "C")


def _db() -> sqlite3.Connection:
    conn = sqlite3.connect(str(data_dir() / "sales_lessons.db"), timeout=10)
    conn.execute(
        "CREATE TABLE IF NOT EXISTS lead_log ("
        "id INTEGER PRIMARY KEY AUTOINCREMENT, email TEXT NOT NULL,"
        " kind TEXT NOT NULL, detail TEXT, ts REAL NOT NULL)"
    )
    conn.execute("CREATE INDEX IF NOT EXISTS lead_log_email ON lead_log(email)")
    conn.execute(
        "CREATE TABLE IF NOT EXISTS lessons ("
        "id INTEGER PRIMARY KEY AUTOINCREMENT, scope TEXT NOT NULL,"
        " text TEXT NOT NULL UNIQUE, weight REAL NOT NULL DEFAULT 1,"
        " source TEXT, created_at REAL NOT NULL)"
    )
    return conn


def _norm(email: str) -> str:
    return (email or "").strip().lower()


def log_event(email: str, kind: str, detail: str = "") -> None:
    """Append one LOGBOOK line. Never raises (sits on send/receive paths)."""
    try:
        with _db() as conn:
            conn.execute(
                "INSERT INTO lead_log(email, kind, detail, ts) VALUES (?, ?, ?, ?)",
                (_norm(email), kind, (detail or "")[:300], time.time()),
            )
    except Exception as err:
        logger.warning("[LESSONS] log_event failed: %s", err)


def timeline(email: str, limit: int = 20) -> List[Dict]:
    try:
        with _db() as conn:
            rows = conn.execute(
                "SELECT kind, detail, ts FROM lead_log WHERE email = ?"
                " ORDER BY ts DESC LIMIT ?", (_norm(email), int(limit)),
            ).fetchall()
        return [{"kind": k, "detail": d, "ts": t} for k, d, t in rows]
    except Exception:
        return []


def record_lesson(text: str, scope: str = "outreach", weight: float = 1.0,
                  source: str = "") -> None:
    """Upsert a LESSONS line; repeats raise its weight (cap 10)."""
    t = (text or "").strip()
    if not t:
        return
    try:
        with _db() as conn:
            conn.execute(
                "INSERT INTO lessons(scope, text, weight, source, created_at)"
                " VALUES (?, ?, ?, ?, ?)"
                " ON CONFLICT(text) DO UPDATE SET weight = MIN(10, weight + 1)",
                (scope, t[:400], float(weight), source[:100], time.time()),
            )
    except Exception as err:
        logger.warning("[LESSONS] record_lesson failed: %s", err)


def lessons_for(scope: str = "outreach", limit: int = 5) -> List[str]:
    try:
        with _db() as conn:
            rows = conn.execute(
                "SELECT text FROM lessons WHERE scope = ?"
                " ORDER BY weight DESC, created_at DESC LIMIT ?", (scope, int(limit)),
            ).fetchall()
        return [r[0] for r in rows]
    except Exception:
        return []


def reply_outcome_lesson(email: str, positive: Optional[bool], note: str = "") -> None:
    """Turn a reply into a LOGBOOK entry and (if clear) a LESSONS line."""
    log_event(email, "replied", note)
    if positive is True:
        log_event(email, "positive", note)
        record_lesson("Replies that asked for pricing or a link came from Touch 1 with a "
                      "specific hook line; lead with the concrete detail.", scope="outreach")
    elif positive is False:
        log_event(email, "negative", note)
        record_lesson("A 'not now' reply should close the thread politely in one line "
                      "and stop all follow-ups for that lead.", scope="outreach")


# ---------------------------------------------------------------------------
# subject-line variants
# ---------------------------------------------------------------------------

def variant_for(email: str) -> str:
    """Stable A/B/C per address so the same lead always sees one variant."""
    h = hashlib.sha1(_norm(email).encode()).hexdigest()
    return VARIANTS[int(h[:8], 16) % len(VARIANTS)]


def subject_for(variant: str, org: str) -> str:
    org = (org or "your team").strip() or "your team"
    if variant == "B":
        return f"{org}: a question about your payment flow"
    if variant == "C":
        return f"Security review for {org}'s payment path"
    return f"Payment flow review for {org}"


def variant_stats() -> Dict[str, Dict[str, int]]:
    """Sent / replied counts per variant from the LOGBOOK (detail holds 'v=A')."""
    out = {v: {"sent": 0, "replied": 0} for v in VARIANTS}
    try:
        with _db() as conn:
            for kind, detail, n in conn.execute(
                    "SELECT kind, detail, COUNT(*) FROM lead_log"
                    " WHERE kind = 'sent' AND detail LIKE 'v=_%' GROUP BY kind, detail"):
                v = detail[2:3]
                if v in out:
                    out[v]["sent"] += int(n)
            rows = conn.execute(
                "SELECT substr(s.detail, 3, 1) AS v, COUNT(DISTINCT r.email)"
                " FROM lead_log s JOIN lead_log r ON r.email = s.email AND r.kind = 'replied'"
                " WHERE s.kind = 'sent' AND s.detail LIKE 'v=_%' GROUP BY v").fetchall()
            for v, n in rows:
                if v in out:
                    out[v]["replied"] = int(n)
    except Exception:
        pass
    return out

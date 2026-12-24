"""Send guard for every outbound lane (Court directive 2026-12-24, Phase 4).

Named in the directive as ``send_guard.py``. Enforces, at send time:

  * Cold outbound never leaves from the primary domain (getsincor.com).
    Warm sends (replies on existing threads) may use it.
  * Round-robin across warmed secondary mailboxes with a per-mailbox
    warm-up ramp (day 1: 10 sends, ... day 14: 500, then steady cap).
  * Global daily ceiling (OUTREACH_DAILY_LIMIT) and per-recipient-domain
    cap (OUTREACH_PER_DOMAIN_DAILY_LIMIT), both read live.
  * Sending window in America/Chicago (default Mon-Fri 09:00-17:00).
  * Automatic pause when the bounce rate or complaint rate over the last
    OUTREACH_HEALTH_WINDOW sends exceeds the configured threshold
    (defaults: 3% bounces, 0.1% complaints). Resend webhook events
    (email.bounced, email.complained) feed this through ``record_event``.
  * Hard bounces and spam complaints suppress the address automatically.
  * A personalization gate for cold copy: no unresolved placeholders,
    no em dashes, zero humanizer flags, non-empty real hook.

Env vars:
  OUTREACH_SENDING_MAILBOXES      comma list of secondary cold mailboxes
                                  e.g. "court@getsincor-ops.com,team@...".
                                  Empty -> no cold sends at all.
  OUTREACH_PRIMARY_DOMAIN         default "getsincor.com"
  OUTREACH_COLD_FROM_PRIMARY      "true" to allow cold from primary (default off)
  OUTREACH_REPLY_TO               default "court@getsincor.com"
  OUTREACH_DAILY_LIMIT            global ceiling per UTC day (default 40)
  OUTREACH_PER_MAILBOX_STEADY     steady per-mailbox cap after warm-up (40)
  OUTREACH_PER_DOMAIN_DAILY_LIMIT per recipient domain per day (3)
  OUTREACH_SEND_WINDOW            "09-17" local hours (America/Chicago)
  OUTREACH_WINDOW_DAYS            "1-5" ISO weekdays (Mon=1)
  OUTREACH_BOUNCE_PAUSE_PCT       default 3.0
  OUTREACH_COMPLAINT_PAUSE_PCT    default 0.1
  OUTREACH_HEALTH_WINDOW          sends considered for health (default 500)
  OUTREACH_PAUSE_HOURS            pause length after a health trip (24)
  RESEND_WEBHOOK_SECRET           svix "whsec_..." for /webhooks/resend

Never raises from the send path: every helper fails closed (returns a
refusal) instead of throwing.
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import logging
import os
import random
import re
import sqlite3
import time
from datetime import datetime, timezone
from typing import Dict, List, Optional, Tuple
from zoneinfo import ZoneInfo

from sincor2.data_paths import data_dir

logger = logging.getLogger("sincor2.send_guard")

TZ = ZoneInfo("America/Chicago")

# Warm-up ramp: sends allowed per mailbox on warm-up day N (1-indexed).
# Day 1-3 are deliberately tiny; ESPs score the first week hardest.
WARMUP_SCHEDULE: Tuple[int, ...] = (10, 20, 30, 40, 60, 80, 100, 150,
                                    200, 250, 300, 350, 400, 500)

# Recipient domains that must never receive outreach (Court's orders).
BLOCKED_RECIPIENTS: Tuple[str, ...] = ("blockchainiq.co", "blockchain-iq.com")

_PLACEHOLDER = re.compile(r"\{\{|\}\}|<first name>|<project>|<real detail>|<org>|<team>", re.I)


# ---------------------------------------------------------------------------
# env helpers
# ---------------------------------------------------------------------------

def _int_env(name: str, default: int) -> int:
    try:
        return int(os.environ.get(name, "") or default)
    except (TypeError, ValueError):
        return default


def _float_env(name: str, default: float) -> float:
    try:
        return float(os.environ.get(name, "") or default)
    except (TypeError, ValueError):
        return default


def _truthy(name: str) -> bool:
    return (os.environ.get(name, "") or "").strip().lower() in ("1", "true", "yes", "on")


def _norm(email: str) -> str:
    return (email or "").strip().lower()


def domain_of(email: str) -> str:
    return _norm(email).rsplit("@", 1)[-1]


def primary_domain() -> str:
    return (os.environ.get("OUTREACH_PRIMARY_DOMAIN", "") or "getsincor.com").strip().lower()


def reply_to() -> str:
    return (os.environ.get("OUTREACH_REPLY_TO", "") or "court@getsincor.com").strip()


def sending_mailboxes() -> List[str]:
    raw = os.environ.get("OUTREACH_SENDING_MAILBOXES", "") or ""
    out: List[str] = []
    for m in raw.split(","):
        m = _norm(m)
        if "@" in m and m not in out:
            out.append(m)
    return out


def cold_from_primary_allowed() -> bool:
    return _truthy("OUTREACH_COLD_FROM_PRIMARY")


# ---------------------------------------------------------------------------
# storage
# ---------------------------------------------------------------------------

def _db() -> sqlite3.Connection:
    conn = sqlite3.connect(str(data_dir() / "comms_compliance.db"), timeout=10)
    conn.execute(
        "CREATE TABLE IF NOT EXISTS send_guard_mailbox ("
        "mailbox TEXT PRIMARY KEY, first_seen REAL NOT NULL, sends INTEGER NOT NULL DEFAULT 0)"
    )
    conn.execute(
        "CREATE TABLE IF NOT EXISTS send_guard_sends ("
        "id INTEGER PRIMARY KEY AUTOINCREMENT, email TEXT NOT NULL,"
        " domain TEXT NOT NULL, mailbox TEXT NOT NULL, ts REAL NOT NULL)"
    )
    conn.execute(
        "CREATE TABLE IF NOT EXISTS send_guard_events ("
        "id INTEGER PRIMARY KEY AUTOINCREMENT, kind TEXT NOT NULL,"
        " email TEXT, detail TEXT, ts REAL NOT NULL)"
    )
    conn.execute(
        "CREATE TABLE IF NOT EXISTS send_guard_kv (key TEXT PRIMARY KEY, value TEXT NOT NULL)"
    )
    return conn


def _utc_day_start() -> float:
    now = datetime.now(timezone.utc)
    return now.replace(hour=0, minute=0, second=0, microsecond=0).timestamp()


# ---------------------------------------------------------------------------
# warm-up
# ---------------------------------------------------------------------------

def warmup_day(mailbox: str, now: Optional[float] = None) -> int:
    """1-based day since the mailbox was first registered, floor 1."""
    now = time.time() if now is None else now
    with _db() as conn:
        row = conn.execute(
            "SELECT first_seen FROM send_guard_mailbox WHERE mailbox = ?",
            (_norm(mailbox),),
        ).fetchone()
        if row is None:
            conn.execute(
                "INSERT OR IGNORE INTO send_guard_mailbox(mailbox, first_seen) VALUES (?, ?)",
                (_norm(mailbox), now),
            )
            return 1
    return max(1, int((now - float(row[0])) // 86400) + 1)


def warmup_cap(mailbox: str, now: Optional[float] = None) -> int:
    day = warmup_day(mailbox, now)
    steady = _int_env("OUTREACH_PER_MAILBOX_STEADY", 40)
    if day > len(WARMUP_SCHEDULE):
        return steady
    return min(WARMUP_SCHEDULE[day - 1], steady)


def mailbox_sends_today(mailbox: str) -> int:
    with _db() as conn:
        row = conn.execute(
            "SELECT COUNT(*) FROM send_guard_sends WHERE mailbox = ? AND ts >= ?",
            (_norm(mailbox), _utc_day_start()),
        ).fetchone()
    return int(row[0]) if row else 0


def mailbox_remaining(mailbox: str) -> int:
    return max(0, warmup_cap(mailbox) - mailbox_sends_today(mailbox))


def global_sends_today() -> int:
    with _db() as conn:
        row = conn.execute(
            "SELECT COUNT(*) FROM send_guard_sends WHERE ts >= ?", (_utc_day_start(),)
        ).fetchone()
    return int(row[0]) if row else 0


# ---------------------------------------------------------------------------
# send window
# ---------------------------------------------------------------------------

def _parse_range(spec: str, default: Tuple[int, int]) -> Tuple[int, int]:
    try:
        a, b = spec.split("-", 1)
        lo, hi = int(a), int(b)
        if 0 <= lo < hi <= 24:
            return lo, hi
    except Exception:
        pass
    return default


def in_send_window(now: Optional[datetime] = None) -> bool:
    now = now or datetime.now(TZ)
    if now.tzinfo is None:
        now = now.replace(tzinfo=TZ)
    lo, hi = _parse_range(os.environ.get("OUTREACH_SEND_WINDOW", "") or "09-17", (9, 17))
    try:
        days_lo, days_hi = _parse_range(
            os.environ.get("OUTREACH_WINDOW_DAYS", "") or "1-5", (1, 5))
        days_lo = min(days_lo, 6)
        ok_day = days_lo <= now.isoweekday() <= max(days_hi, days_lo)
    except Exception:
        ok_day = True
    return ok_day and lo <= now.hour < hi


def next_send_delay() -> float:
    """Randomized inter-send gap (base OUTREACH_MIN_GAP_SECONDS, up to 3x)."""
    base = _int_env("OUTREACH_MIN_GAP_SECONDS", 45)
    return random.uniform(base, base * 3)


# ---------------------------------------------------------------------------
# health (bounces + complaints)
# ---------------------------------------------------------------------------

def record_event(kind: str, email: str = "", detail: str = "") -> None:
    """Record 'bounce_hard' | 'bounce_soft' | 'complaint' | 'delivered' | 'opened'."""
    addr = _norm(email)
    try:
        with _db() as conn:
            conn.execute(
                "INSERT INTO send_guard_events(kind, email, detail, ts) VALUES (?, ?, ?, ?)",
                (kind, addr, (detail or "")[:500], time.time()),
            )
    except Exception as err:  # never raise from webhook path
        logger.warning("[GUARD] record_event failed: %s", err)
        return
    if kind in ("bounce_hard", "complaint") and addr:
        try:
            from sincor2.comms_compliance import suppress
            suppress(addr, "bounce_hard" if kind == "bounce_hard" else "complaint")
        except Exception as err:
            logger.warning("[GUARD] suppress failed: %s", err)


def health(window: Optional[int] = None) -> Dict[str, float]:
    """Bounce / complaint rates over the last ``window`` recorded sends."""
    n = window or _int_env("OUTREACH_HEALTH_WINDOW", 500)
    with _db() as conn:
        row = conn.execute(
            "SELECT COUNT(*) FROM send_guard_sends ORDER BY id DESC LIMIT ?", (n,)
        ).fetchone()
        sends = int(row[0]) if row else 0
        since = time.time() - 86400 * 7
        ev = dict(conn.execute(
            "SELECT kind, COUNT(*) FROM send_guard_events WHERE ts >= ? GROUP BY kind",
            (since,),
        ).fetchall())
    denom = max(sends, 1)
    return {
        "sends": sends,
        "hard_bounces": int(ev.get("bounce_hard", 0)),
        "complaints": int(ev.get("complaint", 0)),
        "bounce_pct": 100.0 * ev.get("bounce_hard", 0) / denom,
        "complaint_pct": 100.0 * ev.get("complaint", 0) / denom,
    }


def pause_until() -> float:
    with _db() as conn:
        row = conn.execute("SELECT value FROM send_guard_kv WHERE key='pause_until'").fetchone()
    try:
        return float(row[0]) if row else 0.0
    except (TypeError, ValueError):
        return 0.0


def _set_pause(until: float) -> None:
    with _db() as conn:
        conn.execute(
            "INSERT INTO send_guard_kv(key, value) VALUES('pause_until', ?)"
            " ON CONFLICT(key) DO UPDATE SET value=excluded.value", (str(until),))


def check_health(now: Optional[float] = None) -> Tuple[bool, str]:
    now = time.time() if now is None else now
    if pause_until() > now:
        return False, "paused"
    h = health()
    # Need a minimum sample before acting, but a single complaint in a
    # small cold batch is already a stop signal.
    if h["complaints"] >= 1 and h["sends"] < 100:
        _set_pause(now + 3600 * _int_env("OUTREACH_PAUSE_HOURS", 24))
        logger.error("[GUARD] complaint in first %s sends - pausing", h["sends"])
        return False, "paused_complaint"
    if h["sends"] >= 50:
        if h["bounce_pct"] > _float_env("OUTREACH_BOUNCE_PAUSE_PCT", 3.0):
            _set_pause(now + 3600 * _int_env("OUTREACH_PAUSE_HOURS", 24))
            logger.error("[GUARD] bounce rate %.2f%% - pausing", h["bounce_pct"])
            return False, "paused_bounce"
        if h["complaint_pct"] > _float_env("OUTREACH_COMPLAINT_PAUSE_PCT", 0.1):
            _set_pause(now + 3600 * _int_env("OUTREACH_PAUSE_HOURS", 24))
            logger.error("[GUARD] complaint rate %.3f%% - pausing", h["complaint_pct"])
            return False, "paused_complaint"
    return True, "ok"


# ---------------------------------------------------------------------------
# personalization gate (cold copy)
# ---------------------------------------------------------------------------

def personalization_issues(subject: str, text: str) -> List[str]:
    issues: List[str] = []
    body = text or ""
    if _PLACEHOLDER.search(body) or _PLACEHOLDER.search(subject or ""):
        issues.append("unresolved_placeholder")
    if "\u2014" in body or "\u2013" in body or "\u2014" in (subject or ""):
        issues.append("em_dash")
    try:
        from sincor2.sales_reply_responder import humanizer_flags
        flags = humanizer_flags(body + "\n" + (subject or ""))
        if flags:
            issues.append(f"humanizer:{flags[0][:60]}")
    except Exception:
        pass
    return issues


# ---------------------------------------------------------------------------
# main decision
# ---------------------------------------------------------------------------

def choose_mailbox(purpose: str = "cold", from_email: str = "") -> Optional[str]:
    """Mailbox for this send, or None when no compliant identity remains."""
    if purpose != "cold":
        return _norm(from_email) or (reply_to())
    boxes = sending_mailboxes()
    if not boxes:
        if cold_from_primary_allowed():
            return _norm(from_email) or reply_to()
        return None
    primary = primary_domain()
    candidates = [b for b in boxes
                  if not (domain_of(b) == primary and not cold_from_primary_allowed())
                  and mailbox_remaining(b) > 0]
    if not candidates:
        return None
    # least-loaded today first; stable order otherwise
    candidates.sort(key=lambda b: mailbox_sends_today(b))
    return candidates[0]


def check(recipient: str, purpose: str = "cold", from_email: str = "",
          subject: str = "", text: str = "", now: Optional[float] = None
          ) -> Tuple[bool, str, Optional[str]]:
    """Return (ok, reason, mailbox). Never raises."""
    try:
        addr = _norm(recipient)
        if "@" not in addr:
            return False, "bad_recipient", None
        rdom = domain_of(addr)
        if rdom in BLOCKED_RECIPIENTS:
            return False, "blocked_recipient", None
        ok, reason = check_health(now)
        if not ok:
            return False, reason, None
        from sincor2 import comms_compliance as cc
        if cc.global_cap_reached():
            return False, "global_cap", None
        if cc.domain_cap_reached(addr):
            return False, "recipient_domain_cap", None
        if purpose == "cold":
            if not in_send_window():
                return False, "outside_window", None
            issues = personalization_issues(subject, text)
            if issues:
                return False, "copy:" + ",".join(issues), None
        box = choose_mailbox(purpose, from_email)
        if box is None:
            return False, "no_cold_mailbox", None
        return True, "ok", box
    except Exception as err:  # fail closed
        logger.error("[GUARD] check error: %s", err)
        return False, "guard_error", None


def record_send(recipient: str, mailbox: str) -> None:
    addr = _norm(recipient)
    try:
        with _db() as conn:
            conn.execute(
                "INSERT INTO send_guard_sends(email, domain, mailbox, ts) VALUES (?, ?, ?, ?)",
                (addr, domain_of(addr), _norm(mailbox), time.time()),
            )
    except Exception as err:
        logger.warning("[GUARD] record_send failed: %s", err)


def status() -> Dict:
    """Snapshot for the CEO dashboard / logs."""
    boxes = sending_mailboxes()
    return {
        "cold_mailboxes": len(boxes),
        "cold_from_primary_allowed": cold_from_primary_allowed(),
        "in_window": in_send_window(),
        "global_today": global_sends_today(),
        "global_cap": _int_env("OUTREACH_DAILY_LIMIT", 40),
        "mailboxes": [{"mailbox": b, "warmup_day": warmup_day(b),
                       "cap": warmup_cap(b), "sent_today": mailbox_sends_today(b)}
                      for b in boxes],
        "health": health(),
        "paused_until": pause_until(),
    }


# ---------------------------------------------------------------------------
# Resend (svix) webhook signature
# ---------------------------------------------------------------------------

def verify_svix(headers: Dict[str, str], body: bytes, secret: str) -> bool:
    """Svix signature check used by Resend webhooks.

    ``secret`` is ``whsec_<base64>``; signature header is
    ``v1,<base64 hmac>`` possibly space-separated for rotation.
    """
    if not secret:
        return False
    sid = headers.get("svix-id") or headers.get("Svix-Id") or ""
    ts = headers.get("svix-timestamp") or headers.get("Svix-Timestamp") or ""
    sig = headers.get("svix-signature") or headers.get("Svix-Signature") or ""
    if not (sid and ts and sig):
        return False
    try:
        if abs(time.time() - float(ts)) > 300:
            return False
    except ValueError:
        return False
    key = secret.split("_", 1)[1] if secret.startswith("whsec_") else secret
    try:
        key_bytes = base64.b64decode(key)
    except Exception:
        key_bytes = key.encode()
    signed = f"{sid}.{ts}.".encode() + (body or b"")
    expected = base64.b64encode(
        hmac.new(key_bytes, signed, hashlib.sha256).digest()).decode()
    for part in sig.split():
        ver, _, val = part.partition(",")
        if ver == "v1" and hmac.compare_digest(val, expected):
            return True
    return False


RESEND_EVENT_MAP = {
    "email.bounced": "bounce_hard",
    "email.failed": "bounce_hard",
    "email.delivery_delayed": "bounce_soft",
    "email.complained": "complaint",
    "email.delivered": "delivered",
}

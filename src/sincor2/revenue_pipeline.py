"""Revenue pipeline: leads, referral capture, and the rewards ledger.

Why this exists
---------------
The store sells services that start with a conversation (free VENOM scan
-> $3,500 Pilot -> $9,500 Flagship -> PARAHELION inquiry). Before this
module, two of those conversations left no durable trace on the server:
the ``/contact`` form only wrote a log line, and the free scan kept
nothing about the visitor. Both are revenue leaks. This module is the
single durable record for:

  * **leads** — every sales inquiry, scan result, referral join, and
    newsletter opt-in (one row per event, deduped on email+kind within
    an hour so a refreshed form does not inflate counts);
  * **referrals** — a per-owner referral code, click and signup
    counters, and credited amounts;
  * **a hash-chained event log** — every referral event is appended
    with the SHA-256 of (previous hash, event, meta), so a later rewrite
    of history breaks the chain and ``verify_chain()`` says so.

Rewards policy (founder-editable, env-overridable)
--------------------------------------------------
Rewards are **store credit toward a future SINCOR engagement**. They
are not cash, not tokens, not investment returns, and carry no profit
expectation. The public /rewards page renders the policy read from
this module, so the page and the ledger can never drift.

  SINCOR_REWARD_DIRECT_PCT      % of a referred first engagement (10)
  SINCOR_REWARD_DIRECT_CAP_USD  cap in whole USD (2500)
  SINCOR_REWARD_SECOND_PCT      % paid one level up the chain (3)
  SINCOR_REWARD_SECOND_CAP_USD  cap in whole USD (750)
  SINCOR_REWARD_MIN_ENGAGEMENT_USD  engagements below this earn nothing (3500)

Recursion is deliberately bounded: rewards recurse exactly **one**
level up (the referrer's referrer), never deeper, and only on the
**first** paid engagement of each code. The second-level credit is
itself once per up-code (its slot is consumed when paid) and capped
per code over its lifetime at ``SINCOR_REWARD_SECOND_CAP_USD``; it is
withheld when the direct and second-level credits would land with the
same operator. Every credit is written to the event log as
``reward_pending``; it becomes ``reward_approved`` only when the
founder approves it and ``reward_paid`` only when it is paid out. The
ledger never marks money as paid by itself. The chain's per-code head
hash and event count are committed in ``referral_chain_heads``,
outside the events table, so ``verify_chain()`` also detects deletion
of tail events, not just edits to surviving rows.

Safety posture
--------------
* ``SINCOR_REVENUE_PIPELINE=0`` disables every write (reads still work);
  the routes then answer a polite 503/redirect instead of dropping data.
* Input is validated and truncated; emails must look like emails; codes
  are ``[A-Z0-9]{4,12}``; nothing is rendered with ``|safe``.
* No file contents, no secrets, no wallet keys are ever stored. The scan
  route passes only the rating and finding counts.
* SQLite with WAL, short busy timeouts, parameterized SQL only.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import secrets
import sqlite3
import threading
import time
from typing import Any, Dict, List, Optional, Tuple

from sincor2.data_paths import data_dir

LEAD_KINDS = frozenset({"sales_inquiry", "scan_result", "referral_join", "newsletter"})
REFERRAL_EVENTS = frozenset(
    {
        "click",
        "signup",
        "inquiry",
        "scan",
        "payment",
        "reward_pending",
        "reward_approved",
        "reward_paid",
        "blocked",
    }
)

_EMAIL_RE = re.compile(r"^[^@\s<>]{1,64}@[A-Za-z0-9][A-Za-z0-9.-]{0,188}\.[A-Za-z]{2,24}$")
_CODE_RE = re.compile(r"^[A-Z0-9]{4,12}$")
_DISPOSABLE = frozenset(
    {
        "mailinator.com",
        "guerrillamail.com",
        "guerrillamail.net",
        "10minutemail.com",
        "temp-mail.org",
        "yopmail.com",
        "trashmail.com",
        "sharklasers.com",
    }
)
_EXAMPLE = frozenset({"example.com", "example.org", "example.net", "localhost"})
_CODE_ALPHABET = "ABCDEFGHJKLMNPQRSTUVWXYZ23456789"  # no 0/O/1/I ambiguity
_DEDUPE_SECONDS = 3600
_MAX_META = 2048

_lock = threading.Lock()

# ---------------------------------------------------------------------------
# small helpers
# ---------------------------------------------------------------------------


# Pilot -> Flagship upgrade (founder priority 2026-12-15): the same customer
# buys the Pilot first, then the Flagship. The Pilot fee is credited toward
# the Flagship if the customer moves within PILOT_CREDIT_DAYS of delivery.
PILOT_CENTS = 350_000
FLAGSHIP_CENTS = 950_000
PILOT_CREDIT_DAYS = 30


def pilot_credit_cents(pilot_paid_cents: int = PILOT_CENTS) -> int:
    """Credit toward the Flagship for a delivered Pilot. Never exceeds the fee."""
    try:
        paid = int(pilot_paid_cents)
    except (TypeError, ValueError):
        return 0
    return max(0, min(paid, PILOT_CENTS))


def credit_balance_cents(pilot_paid_cents: int = PILOT_CENTS) -> int:
    """Flagship balance after the Pilot credit is applied."""
    return max(0, FLAGSHIP_CENTS - pilot_credit_cents(pilot_paid_cents))


def credit_deadline(delivered_iso: str) -> Optional[str]:
    """ISO date of the last day the Pilot credit applies (delivery + 30 days)."""
    from datetime import date, datetime, timedelta

    raw = (delivered_iso or "").strip()
    if not raw:
        return None
    try:
        d = date.fromisoformat(raw[:10])
    except ValueError:
        try:
            d = datetime.fromisoformat(raw.replace("Z", "+00:00")).date()
        except ValueError:
            return None
    return (d + timedelta(days=PILOT_CREDIT_DAYS)).isoformat()


def enabled() -> bool:
    raw = (os.environ.get("SINCOR_REVENUE_PIPELINE", "1") or "1").strip().lower()
    return raw not in ("0", "false", "no", "off")


def normalize_email(raw: str) -> str:
    return (raw or "").strip().lower()


def valid_email(raw: str) -> bool:
    addr = normalize_email(raw)
    if len(addr) > 254 or not _EMAIL_RE.match(addr):
        return False
    domain = addr.rsplit("@", 1)[-1]
    if domain in _EXAMPLE or domain in _DISPOSABLE:
        return False
    return True


def valid_code(raw: str) -> bool:
    return bool(_CODE_RE.match((raw or "").strip().upper()))


def mask_email(raw: str) -> str:
    addr = normalize_email(raw)
    if "@" not in addr:
        return ""
    local, domain = addr.split("@", 1)
    keep = local[:2] if len(local) > 2 else local[:1]
    return f"{keep}***@{domain}"


def _clamp(text: Any, n: int) -> str:
    s = "" if text is None else str(text)
    return s.replace("\x00", "").strip()[:n]


def _int_env(name: str, default: int) -> int:
    try:
        return int(os.environ.get(name, "") or default)
    except (TypeError, ValueError):
        return default


def reward_policy() -> Dict[str, int]:
    """Current reward policy. Read live from env so a page reload is enough."""
    direct_pct = max(0, min(50, _int_env("SINCOR_REWARD_DIRECT_PCT", 10)))
    direct_cap = max(0, _int_env("SINCOR_REWARD_DIRECT_CAP_USD", 2500))
    second_pct = max(0, min(20, _int_env("SINCOR_REWARD_SECOND_PCT", 3)))
    second_cap = max(0, _int_env("SINCOR_REWARD_SECOND_CAP_USD", 750))
    floor = max(0, _int_env("SINCOR_REWARD_MIN_ENGAGEMENT_USD", 3500))
    return {
        "direct_pct": direct_pct,
        "direct_cap_cents": direct_cap * 100,
        "second_pct": second_pct,
        "second_cap_cents": second_cap * 100,
        "min_engagement_cents": floor * 100,
        "max_depth": 1,
    }


def credit_for_payment(amount_cents: int, pct: int, cap_cents: int, floor_cents: int) -> int:
    """Store credit for a payment. Integer cents, never negative, never above cap."""
    if amount_cents < floor_cents or amount_cents <= 0:
        return 0
    return min(cap_cents, (amount_cents * pct) // 100)


# ---------------------------------------------------------------------------
# storage
# ---------------------------------------------------------------------------


def _db_path():
    return data_dir() / "revenue_pipeline.db"


def _connect() -> sqlite3.Connection:
    path = _db_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(path), timeout=10)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL")
    conn.executescript(
        """
        CREATE TABLE IF NOT EXISTS leads (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            ts REAL NOT NULL,
            kind TEXT NOT NULL,
            email TEXT NOT NULL,
            name TEXT NOT NULL DEFAULT '',
            source TEXT NOT NULL DEFAULT '',
            detail TEXT NOT NULL DEFAULT '',
            rating TEXT NOT NULL DEFAULT '',
            status TEXT NOT NULL DEFAULT 'new',
            ref_code TEXT NOT NULL DEFAULT '',
            meta TEXT NOT NULL DEFAULT '{}',
            ack_sent INTEGER NOT NULL DEFAULT 0,
            notified INTEGER NOT NULL DEFAULT 0
        );
        CREATE INDEX IF NOT EXISTS idx_leads_email ON leads(email);
        CREATE INDEX IF NOT EXISTS idx_leads_kind_ts ON leads(kind, ts);
        CREATE TABLE IF NOT EXISTS referrals (
            code TEXT PRIMARY KEY,
            owner_email TEXT NOT NULL UNIQUE,
            created_ts REAL NOT NULL,
            clicks INTEGER NOT NULL DEFAULT 0,
            signups INTEGER NOT NULL DEFAULT 0,
            paid_engagements INTEGER NOT NULL DEFAULT 0,
            credited_cents INTEGER NOT NULL DEFAULT 0,
            status TEXT NOT NULL DEFAULT 'active'
        );
        CREATE TABLE IF NOT EXISTS referral_events (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            ts REAL NOT NULL,
            code TEXT NOT NULL,
            event TEXT NOT NULL,
            meta TEXT NOT NULL DEFAULT '{}',
            prev_hash TEXT NOT NULL DEFAULT '',
            hash TEXT NOT NULL
        );
        CREATE INDEX IF NOT EXISTS idx_revents_code ON referral_events(code);
        CREATE TABLE IF NOT EXISTS referral_chain_heads (
            code TEXT PRIMARY KEY,
            head_hash TEXT NOT NULL,
            event_count INTEGER NOT NULL
        );
        CREATE TABLE IF NOT EXISTS email_outbox (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            ts REAL NOT NULL,
            email TEXT NOT NULL,
            kind TEXT NOT NULL,
            status TEXT NOT NULL,
            detail TEXT NOT NULL DEFAULT ''
        );
        """
    )
    # W-262 migration: lifetime second-level credit accounting on referrals.
    # DBs created before these columns existed get them with a zero default,
    # which matches their pre-fix state (no second-level slot consumed yet).
    ref_cols = {r["name"] for r in conn.execute("PRAGMA table_info(referrals)")}
    if "second_credits" not in ref_cols:
        conn.execute(
            "ALTER TABLE referrals ADD COLUMN second_credits INTEGER NOT NULL DEFAULT 0"
        )
    if "second_credited_cents" not in ref_cols:
        conn.execute(
            "ALTER TABLE referrals ADD COLUMN second_credited_cents INTEGER NOT NULL DEFAULT 0"
        )
    # W-264: referral_chain_heads is NEVER backfilled here. An earlier
    # W-263 backfill re-established heads from the current event rows
    # whenever the heads table was completely empty, which let a DB-write
    # attacker delete tail events (e.g. a reward_paid record) AND wipe
    # referral_chain_heads, then have the truncated chain silently
    # re-anchored on the next connect — verify_chain passed and the
    # deletion was undetectable. Heads are now established only by
    # _append_event (atomically, as events are appended) or by the
    # explicit one-time migrate_chain_heads() below, run deliberately by
    # an operator on a legacy DB whose event rows are trusted. An empty
    # or wiped heads table therefore fails closed in verify_chain:
    # events with no committed head cannot be vouched for.
    return conn


def migrate_chain_heads() -> int:
    """Explicit one-time migration: establish chain heads for legacy DBs.

    For every code that has rows in ``referral_events`` but no row in
    ``referral_chain_heads``, commit the head (tail hash + event count)
    computed from the CURRENT event rows. Returns the number of heads
    established. Existing heads are never overwritten, so this cannot
    re-anchor a chain whose head survived — it only fills gaps.

    This trusts the event rows present at run time, by design: it exists
    for DBs created before referral_chain_heads existed (pre-W-263),
    whose events predate the anchor. Run it once, deliberately, at
    upgrade time — never implicitly on connect (W-264).
    """
    established = 0
    with _connect() as conn:
        for row in conn.execute("SELECT DISTINCT code FROM referral_events").fetchall():
            code = row["code"]
            if conn.execute(
                "SELECT 1 FROM referral_chain_heads WHERE code = ?", (code,)
            ).fetchone():
                continue
            count = conn.execute(
                "SELECT COUNT(*) AS n FROM referral_events WHERE code = ?", (code,)
            ).fetchone()["n"]
            conn.execute(
                "INSERT INTO referral_chain_heads (code, head_hash, event_count) "
                "VALUES (?,?,?)",
                (code, _chain_tail(conn, code), int(count)),
            )
            established += 1
    return established


def _sha(*parts: str) -> str:
    h = hashlib.sha256()
    for part in parts:
        h.update(part.encode("utf-8", "replace"))
        h.update(b"\x1f")
    return h.hexdigest()


def _chain_tail(conn: sqlite3.Connection, code: str) -> str:
    row = conn.execute(
        "SELECT hash FROM referral_events WHERE code = ? ORDER BY id DESC LIMIT 1", (code,)
    ).fetchone()
    return row["hash"] if row else ""


def verify_chain(code: Optional[str] = None) -> bool:
    """True when the event hash chain is intact (per code, or whole table).

    Every link is recomputed, and the recomputed per-code head hash and
    event count are compared against ``referral_chain_heads`` — the anchor
    kept outside the events table (W-263). Deleting tail events (for
    example a ``reward_paid`` record) leaves the surviving rows linking
    cleanly but no longer matching the committed head, so it fails here.
    Wiping the heads table fails closed too (W-264): a code with events
    but no committed head cannot be vouched for, and ``_connect`` never
    re-derives heads from the surviving rows — only the explicit
    ``migrate_chain_heads()`` may establish a missing head.
    """
    with _connect() as conn:
        rows = conn.execute(
            "SELECT id, code, event, meta, prev_hash, hash FROM referral_events "
            + ("WHERE code = ? " if code else "")
            + "ORDER BY id ASC",
            (code.upper(),) if code else (),
        ).fetchall()
        heads = {
            r["code"]: (r["head_hash"], int(r["event_count"]))
            for r in conn.execute(
                "SELECT code, head_hash, event_count FROM referral_chain_heads"
            ).fetchall()
        }
    prev_by_code: Dict[str, str] = {}
    count_by_code: Dict[str, int] = {}
    for r in rows:
        expected_prev = prev_by_code.get(r["code"], "")
        if r["prev_hash"] != expected_prev:
            return False
        if r["hash"] != _sha(r["prev_hash"], r["code"], r["event"], r["meta"]):
            return False
        prev_by_code[r["code"]] = r["hash"]
        count_by_code[r["code"]] = count_by_code.get(r["code"], 0) + 1
    if code:
        check_codes = {code.upper()}
    else:
        check_codes = set(count_by_code) | set(heads)
    for c in check_codes:
        stored = heads.get(c)
        if stored is None:
            # Events with no committed head cannot be vouched for.
            if count_by_code.get(c, 0):
                return False
            continue
        if stored != (prev_by_code.get(c, ""), count_by_code.get(c, 0)):
            return False
    return True


# ---------------------------------------------------------------------------
# leads
# ---------------------------------------------------------------------------


def record_lead(
    kind: str,
    email: str,
    name: str = "",
    source: str = "",
    detail: str = "",
    rating: str = "",
    ref_code: str = "",
    meta: Optional[Dict[str, Any]] = None,
) -> Tuple[Optional[int], str]:
    """Store one lead. Returns (lead_id, error). Errors are plain strings."""
    if not enabled():
        return None, "pipeline_disabled"
    kind = (kind or "").strip().lower()
    if kind not in LEAD_KINDS:
        return None, "invalid_kind"
    addr = normalize_email(email)
    if not valid_email(addr):
        return None, "invalid_email"
    name = _clamp(name, 80)
    source = _clamp(source, 40)
    detail = _clamp(detail, 4000)
    rating = _clamp(rating, 2).upper()
    if rating and rating not in ("A", "B", "C", "D", "F"):
        rating = ""
    code = (ref_code or "").strip().upper()
    if code and not valid_code(code):
        code = ""
    try:
        meta_json = json.dumps(meta or {}, separators=(",", ":"), sort_keys=True)[:_MAX_META]
    except (TypeError, ValueError):
        meta_json = "{}"
    now = time.time()
    with _lock, _connect() as conn:
        if code and conn.execute(
            "SELECT 1 FROM referrals WHERE code = ? AND status = 'active'", (code,)
        ).fetchone() is None:
            code = ""
        dup = conn.execute(
            "SELECT id FROM leads WHERE email = ? AND kind = ? AND ts > ?",
            (addr, kind, now - _DEDUPE_SECONDS),
        ).fetchone()
        if dup:
            lead_id = int(dup["id"])
            conn.execute(
                "UPDATE leads SET detail = CASE WHEN length(?) > length(detail) THEN ? ELSE detail END, "
                "ref_code = CASE WHEN ref_code = '' THEN ? ELSE ref_code END WHERE id = ?",
                (detail, detail, code, lead_id),
            )
        else:
            cur = conn.execute(
                "INSERT INTO leads (ts, kind, email, name, source, detail, rating, ref_code, meta) "
                "VALUES (?,?,?,?,?,?,?,?,?)",
                (now, kind, addr, name, source, detail, rating, code, meta_json),
            )
            lead_id = int(cur.lastrowid)
        if code:
            first = conn.execute(
                "SELECT COUNT(*) AS n FROM leads WHERE email = ? AND ref_code = ?", (addr, code)
            ).fetchone()["n"]
            if first == 1:
                _append_event(conn, code, "signup" if kind != "scan_result" else "scan",
                              {"lead_id": lead_id, "email_masked": mask_email(addr)},
                              {"signups": 1})
        return lead_id, ""


def _append_event(conn: sqlite3.Connection, code: str, event: str, meta: Dict[str, Any],
                  bump: Optional[Dict[str, int]] = None) -> None:
    """Append a hash-chained event and apply counter bumps atomically."""
    meta_json = json.dumps(meta, separators=(",", ":"), sort_keys=True)[:_MAX_META]
    prev = _chain_tail(conn, code)
    now = time.time()
    digest = _sha(prev, code, event, meta_json)
    conn.execute(
        "INSERT INTO referral_events (ts, code, event, meta, prev_hash, hash) VALUES (?,?,?,?,?,?)",
        (now, code, event, meta_json, prev, digest),
    )
    # W-263: commit the chain head (latest hash + event count) outside the
    # events table, in the same transaction, so verify_chain can detect
    # tail truncation of referral_events.
    count = conn.execute(
        "SELECT COUNT(*) AS n FROM referral_events WHERE code = ?", (code,)
    ).fetchone()["n"]
    conn.execute(
        "INSERT INTO referral_chain_heads (code, head_hash, event_count) VALUES (?,?,?) "
        "ON CONFLICT(code) DO UPDATE SET head_hash = excluded.head_hash, "
        "event_count = excluded.event_count",
        (code, digest, int(count)),
    )
    for col, n in (bump or {}).items():
        if col in ("clicks", "signups", "paid_engagements", "credited_cents"):
            conn.execute(f"UPDATE referrals SET {col} = {col} + ? WHERE code = ?", (int(n), code))


def get_lead(lead_id: int) -> Optional[Dict[str, Any]]:
    with _connect() as conn:
        row = conn.execute("SELECT * FROM leads WHERE id = ?", (int(lead_id),)).fetchone()
    return dict(row) if row else None


def list_leads(limit: int = 50, kind: Optional[str] = None) -> List[Dict[str, Any]]:
    limit = max(1, min(int(limit), 500))
    with _connect() as conn:
        if kind:
            rows = conn.execute(
                "SELECT * FROM leads WHERE kind = ? ORDER BY id DESC LIMIT ?", (kind, limit)
            ).fetchall()
        else:
            rows = conn.execute("SELECT * FROM leads ORDER BY id DESC LIMIT ?", (limit,)).fetchall()
    return [dict(r) for r in rows]


def lead_count() -> int:
    with _connect() as conn:
        return int(conn.execute("SELECT COUNT(*) AS n FROM leads").fetchone()["n"])


def mark_lead(lead_id: int, *, ack_sent: Optional[bool] = None,
              notified: Optional[bool] = None, status: Optional[str] = None) -> None:
    sets, params = [], []
    if ack_sent is not None:
        sets.append("ack_sent = ?")
        params.append(1 if ack_sent else 0)
    if notified is not None:
        sets.append("notified = ?")
        params.append(1 if notified else 0)
    if status is not None:
        sets.append("status = ?")
        params.append(_clamp(status, 20))
    if not sets:
        return
    params.append(int(lead_id))
    with _lock, _connect() as conn:
        conn.execute(f"UPDATE leads SET {', '.join(sets)} WHERE id = ?", params)


def record_email(email: str, kind: str, status: str, detail: str = "") -> None:
    with _lock, _connect() as conn:
        conn.execute(
            "INSERT INTO email_outbox (ts, email, kind, status, detail) VALUES (?,?,?,?,?)",
            (time.time(), normalize_email(email), _clamp(kind, 40), _clamp(status, 20),
             _clamp(detail, 300)),
        )


def emails_sent_today() -> int:
    with _connect() as conn:
        row = conn.execute(
            "SELECT COUNT(*) AS n FROM email_outbox WHERE status = 'sent' "
            "AND date(ts, 'unixepoch') = date('now')"
        ).fetchone()
    return int(row["n"]) if row else 0


# ---------------------------------------------------------------------------
# referrals
# ---------------------------------------------------------------------------


def _new_code(conn: sqlite3.Connection) -> str:
    for _ in range(20):
        code = "".join(secrets.choice(_CODE_ALPHABET) for _ in range(6))
        if conn.execute("SELECT 1 FROM referrals WHERE code = ?", (code,)).fetchone() is None:
            return code
    raise RuntimeError("could not allocate referral code")


def create_referral(owner_email: str) -> Tuple[Optional[Dict[str, Any]], str]:
    """Idempotent: one active code per owner email."""
    if not enabled():
        return None, "pipeline_disabled"
    addr = normalize_email(owner_email)
    if not valid_email(addr):
        return None, "invalid_email"
    with _lock, _connect() as conn:
        row = conn.execute("SELECT * FROM referrals WHERE owner_email = ?", (addr,)).fetchone()
        if row:
            return dict(row), ""
        code = _new_code(conn)
        conn.execute(
            "INSERT INTO referrals (code, owner_email, created_ts) VALUES (?,?,?)",
            (code, addr, time.time()),
        )
        _append_event(conn, code, "signup", {"owner_masked": mask_email(addr), "self": True})
        row = conn.execute("SELECT * FROM referrals WHERE code = ?", (code,)).fetchone()
    return dict(row), ""


def get_referral(code: str) -> Optional[Dict[str, Any]]:
    code = (code or "").strip().upper()
    if not valid_code(code):
        return None
    with _connect() as conn:
        row = conn.execute("SELECT * FROM referrals WHERE code = ?", (code,)).fetchone()
    return dict(row) if row else None


def referral_by_email(email: str) -> Optional[Dict[str, Any]]:
    with _connect() as conn:
        row = conn.execute(
            "SELECT * FROM referrals WHERE owner_email = ?", (normalize_email(email),)
        ).fetchone()
    return dict(row) if row else None


def record_click(code: str) -> bool:
    """Count one referral click. Unknown/blocked codes are ignored."""
    if not enabled():
        return False
    code = (code or "").strip().upper()
    if not valid_code(code):
        return False
    with _lock, _connect() as conn:
        row = conn.execute(
            "SELECT status FROM referrals WHERE code = ?", (code,)
        ).fetchone()
        if not row or row["status"] != "active":
            return False
        _append_event(conn, code, "click", {}, {"clicks": 1})
    return True


def _same_operator(email_a: str, email_b: str) -> bool:
    """True when two owner emails are one operator under another spelling.

    Linkage check for self-referral (W-262): identical after normalization,
    or the local parts agree once dots and ``+tags`` are removed — with the
    same domain, or with a gmail/googlemail pair (Google treats those
    domains and dotted locals as one mailbox). Conservative on purpose: a
    match only withholds a second-level credit (which is founder-approved
    store credit to begin with); a miss pays one operator twice on one
    engagement.
    """
    a, b = normalize_email(email_a), normalize_email(email_b)
    if not a or not b or "@" not in a or "@" not in b:
        return False
    if a == b:
        return True
    local_a, domain_a = a.split("@", 1)
    local_b, domain_b = b.split("@", 1)
    canon_a = local_a.replace(".", "").split("+", 1)[0]
    canon_b = local_b.replace(".", "").split("+", 1)[0]
    if canon_a != canon_b:
        return False
    if domain_a == domain_b:
        return True
    return {domain_a, domain_b} == {"gmail.com", "googlemail.com"}


def credit_engagement(code: str, amount_cents: int, *, payment_ref: str = "") -> Dict[str, int]:
    """Credit the first paid engagement for ``code`` (and one level up).

    Returns {"direct_cents": int, "second_cents": int}. Only the FIRST
    payment per code earns anything (``paid_engagements`` 0 -> 1). The
    second-level credit goes to the referrer's own referrer, found by the
    referrer's lead rows carrying another code. It is bounded two ways
    (W-262): the up-code's second-level slot is consumed by its first
    second-level credit (``second_credits`` 0 -> 1) and the amount is
    clamped to that code's remaining lifetime second-level cap; and it is
    withheld when the two levels would pay the same operator (linked
    owner emails, or the up-code's own engagement under the same payment
    reference). Credits are written as ``reward_pending``; approval and
    payout are separate founder actions.
    """
    out = {"direct_cents": 0, "second_cents": 0}
    if not enabled():
        return out
    code = (code or "").strip().upper()
    amount_cents = int(amount_cents)
    if not valid_code(code) or amount_cents <= 0 or amount_cents > 10_000_000_000:
        return out
    pol = reward_policy()
    with _lock, _connect() as conn:
        ref = conn.execute(
            "SELECT * FROM referrals WHERE code = ? AND status = 'active'", (code,)
        ).fetchone()
        if not ref or ref["paid_engagements"] >= 1:
            return out
        direct = credit_for_payment(
            amount_cents, pol["direct_pct"], pol["direct_cap_cents"], pol["min_engagement_cents"]
        )
        conn.execute(
            "UPDATE referrals SET paid_engagements = paid_engagements + 1, "
            "credited_cents = credited_cents + ? WHERE code = ?",
            (direct, code),
        )
        pay_ref = _clamp(payment_ref, 60)
        _append_event(conn, code, "payment", {
            "amount_cents": amount_cents, "ref": pay_ref,
        })
        if direct:
            _append_event(conn, code, "reward_pending", {"cents": direct, "level": 1,
                                                          "note": "store credit; founder approval required"})
        out["direct_cents"] = direct

        # One level up: the referrer's own referrer.
        up = conn.execute(
            "SELECT ref_code FROM leads WHERE email = ? AND ref_code != '' AND ref_code != ? "
            "ORDER BY id ASC LIMIT 1",
            (ref["owner_email"], code),
        ).fetchone()
        if up and valid_code(up["ref_code"]):
            up_code = up["ref_code"]
            up_ref = conn.execute(
                "SELECT * FROM referrals WHERE code = ? AND status = 'active'", (up_code,)
            ).fetchone()
            if up_ref and up_ref["second_credits"] < 1:
                # W-262: the second-level slot is consumed by the credit
                # below (second_credits 0 -> 1) and the amount is clamped
                # to the up-code's remaining lifetime cap, so one up-code
                # can no longer harvest a second-level credit from every
                # downline code's first engagement.
                remaining = max(0, pol["second_cap_cents"] - int(up_ref["second_credited_cents"]))
                second = min(
                    credit_for_payment(
                        amount_cents, pol["second_pct"], pol["second_cap_cents"],
                        pol["min_engagement_cents"],
                    ),
                    remaining,
                )
                # W-262 linkage: never pay level 2 to the same operator
                # who earned the direct credit on this engagement — same
                # owner under another email spelling, or the up-code's own
                # engagement carrying the same payment reference.
                linked = _same_operator(ref["owner_email"], up_ref["owner_email"])
                if not linked and pay_ref:
                    linked = conn.execute(
                        "SELECT 1 FROM referral_events WHERE code = ? AND event = 'payment' "
                        "AND json_extract(meta, '$.ref') = ? LIMIT 1",
                        (up_code, pay_ref),
                    ).fetchone() is not None
                if second and not linked:
                    conn.execute(
                        "UPDATE referrals SET credited_cents = credited_cents + ?, "
                        "second_credited_cents = second_credited_cents + ?, "
                        "second_credits = second_credits + 1 WHERE code = ?",
                        (second, second, up_code),
                    )
                    _append_event(conn, up_code, "reward_pending", {
                        "cents": second, "level": 2, "from_code": code,
                        "note": "second-degree store credit; founder approval required",
                    })
                    out["second_cents"] = second
    return out


def mark_reward(code: str, event: str, cents: int = 0, note: str = "") -> bool:
    """Append an approval/payout/blocked event. Never moves money itself."""
    if event not in ("reward_approved", "reward_paid", "blocked"):
        return False
    code = (code or "").strip().upper()
    if not valid_code(code):
        return False
    with _lock, _connect() as conn:
        if conn.execute("SELECT 1 FROM referrals WHERE code = ?", (code,)).fetchone() is None:
            return False
        _append_event(conn, code, event, {"cents": max(0, int(cents)), "note": _clamp(note, 200)})
        if event == "blocked":
            conn.execute("UPDATE referrals SET status = 'blocked' WHERE code = ?", (code,))
    return True


def leaderboard(n: int = 10) -> List[Dict[str, Any]]:
    n = max(1, min(int(n), 50))
    with _connect() as conn:
        rows = conn.execute(
            "SELECT code, owner_email, signups, clicks, paid_engagements, credited_cents "
            "FROM referrals WHERE status = 'active' ORDER BY credited_cents DESC, signups DESC, clicks DESC "
            "LIMIT ?", (n,)
        ).fetchall()
    return [
        {
            "code": r["code"],
            "owner": mask_email(r["owner_email"]),
            "signups": r["signups"] if "signups" in r.keys() else 0,
            "clicks": r["clicks"],
            "paid_engagements": r["paid_engagements"],
            "credited_cents": r["credited_cents"],
        }
        for r in rows
    ]


def stats() -> Dict[str, Any]:
    with _connect() as conn:
        leads = conn.execute("SELECT COUNT(*) AS n FROM leads").fetchone()["n"]
        refs = conn.execute("SELECT COUNT(*) AS n FROM referrals WHERE status = 'active'").fetchone()["n"]
        clicks = conn.execute("SELECT COALESCE(SUM(clicks),0) AS n FROM referrals").fetchone()["n"]
        pending = conn.execute(
            "SELECT COALESCE(SUM(CAST(json_extract(meta,'$.cents') AS INTEGER)),0) AS n "
            "FROM referral_events WHERE event = 'reward_pending'"
        ).fetchone()["n"]
        approved = conn.execute(
            "SELECT COALESCE(SUM(CAST(json_extract(meta,'$.cents') AS INTEGER)),0) AS n "
            "FROM referral_events WHERE event = 'reward_approved'"
        ).fetchone()["n"]
    return {
        "leads": int(leads),
        "referrals": int(refs),
        "clicks": int(clicks),
        "reward_pending_cents": int(pending or 0),
        "reward_approved_cents": int(approved or 0),
    }


# ---------------------------------------------------------------------------
# tiny per-IP rate limiter (fixed window, in-memory, bounded)
# ---------------------------------------------------------------------------

_rl_lock = threading.Lock()
_rl: Dict[str, Tuple[float, int]] = {}
_RL_MAX = 4096


def rate_ok(key: str, limit: int, window_seconds: int) -> bool:
    """Count one attempt for ``key``. False when over the limit."""
    now = time.monotonic()
    with _rl_lock:
        start, count = _rl.get(key, (now, 0))
        if now - start >= window_seconds:
            start, count = now, 0
        if count >= limit:
            return False
        if key not in _rl and len(_rl) >= _RL_MAX:
            for k in [k for k, (s, _) in _rl.items() if now - s >= window_seconds]:
                del _rl[k]
            if len(_rl) >= _RL_MAX:
                del _rl[min(_rl, key=lambda k: _rl[k][0])]
        _rl[key] = (start, count + 1)
    return True


def reset_rate_limiter() -> None:
    with _rl_lock:
        _rl.clear()

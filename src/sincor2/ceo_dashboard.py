"""Court's private operator dashboard: every number in one place.

Every value carries its source so the page never shows a number
without provenance. Nothing here is estimated: a metric with no data
reads ``None`` and the page shows "—".

Sources
-------
* Auction board: latest ``sincor_board_snapshots`` row (Postgres), the
  same durable state the A2A fabric saves every cycle. Tasks carry
  ``created_at``/``assigned_at``, bids carry ``received_at``, proofs
  carry ``submitted_at``. The activity engine is synthetic (ledger
  only); the page labels it that way.
* Revenue: payment ledger ``payments`` (settled/fulfilled) and PayPal
  ``paypal_orders`` (captured), both in the orders SQLite database.
* Pipeline: CRM ``leads`` and ``sales_training_examples`` in Postgres.
* Approvals: ``ceo_approvals`` table written by this module.
* Treasury: Base RPC ``eth_getBalance`` and USDC ``balanceOf`` for the
  treasury address, cached for 5 minutes.
"""
from __future__ import annotations

import json
import logging
import os
import sqlite3
import time
from datetime import datetime, timedelta, timezone
from statistics import median
from typing import Any, Dict, List, Optional
from zoneinfo import ZoneInfo

logger = logging.getLogger("sincor.ceo")

LOCAL_TZ = ZoneInfo("America/Chicago")
BOARD_RUN_ID = "marketplace-board"  # fallback only; latest row wins
TREASURY = "0x09E2891432827D8835d2E9b83B25e2a5ba9612Ac"
USDC = "0x833589fCD6eDb6E08f4c7C32D4f71b54bdA02913"
BASE_RPCS = ("https://mainnet.base.org", "https://base.llamarpc.com")
PAID_STATES = ("settled", "fulfilled")

# Decisions only Court can make. Seeded once; approving one records
# Court's decision with a timestamp. Nothing here is executed by this
# page.
DEFAULT_APPROVALS: List[Dict[str, str]] = [
    {"key": "biq_send_link", "title": "Send Jeremy the BIQ partner page link",
     "detail": "Private partner page with live signed-record demo, site copy and one-pager is live. "
               "Approve to send the link from court@getsincor.com."},
    {"key": "biq_share_ladder", "title": "Extend BIQ's share to the $497 review and $3,500 Pilot",
     "detail": "15% on review and Pilot closes as well as the Flagship; the ladder pays BIQ more and gives them smaller asks."},
    {"key": "rotate_leaked_mnemonic", "title": "Rotate the leaked BIP-39 mnemonic and plaintext keys",
     "detail": "Mnemonic sits in git history (accounts hold 0 today); AGENT_TEST_WALLET_PK and PLATFORM_TREASURY_SECRET are plaintext in Railway."},
    {"key": "outreach_postal", "title": "Set SINCOR_POSTAL_ADDRESS (or turn off the cold-outreach cycle)",
     "detail": "The 2-hour outreach cycle aborts every run because the postal address is unset. It stays off until you decide."},
    {"key": "void_test_orders", "title": "Void the two unpaid PayPal test orders",
     "detail": "court+checkouttest@sincor.com orders created during live checkout testing."},
    {"key": "outreach_allow_crm_sends",
     "title": "Send cold outreach to the CRM lead list (3,531 web3 builders)",
     "detail": "One-tap go-ahead for the CRM batch: personalized emails from "
               "support@getsincor.com with the postal address and a working opt-out. "
               "Yelp and Google Places keys are invalid, so the CRM list is the live "
               "source. Approving starts sending on the next 2-hour cycle (cap 40/day)."},
    {"key": "protect_main", "title": "Protect main with required CI checks",
     "detail": "main has no branch protection; merges go through without required checks."},
    {"key": "publish_sales_packet",
     "title": "Approve the Proof-of-Work sales packet (4 deliverables)",
     "detail": "Performance Index, On-Chain Proofs sheet, SEAL/VENOM/Parahelion case "
               "studies and Outbound Sequence V2. All numbers are verified production "
               "telemetry; the 40-50k allocation claim is not used. Approve to publish."},
    {"key": "outreach_secondary_domains",
     "title": "Buy and verify 2 to 4 secondary sending domains",
     "detail": "Cold outreach is blocked until secondary mailboxes exist (never cold "
               "from getsincor.com). Add each domain in Resend, set SPF/DKIM/DMARC, "
               "then list mailboxes in OUTREACH_SENDING_MAILBOXES. Ramp to 1k-2k/day: "
               "docs/sales/OUTREACH_SCALE_PLAN.md."},
    {"key": "resend_webhook_secret",
     "title": "Connect the Resend webhook (bounces and complaints)",
     "detail": "In Resend, add webhook https://getsincor.com/webhooks/resend for "
               "email.bounced, email.complained, email.delivered and set "
               "RESEND_WEBHOOK_SECRET to its signing secret. Until then the route "
               "refuses events and the health pause only sees manual marks."},
    {"key": "reply_responder_imap",
     "title": "Enable IMAP on the Zoho mailbox for 5-minute replies",
     "detail": "In Zoho Mail settings, turn on IMAP access, then set a fresh 16-character "
               "app password. The 2-minute reply responder then reads inbound and replies "
               "in-thread."},
]

# Live action items are recomputed on every refresh from real system state
# (mailbox health, payment config, sending capacity, warm threads). They
# are separate from the one-time decisions above: an action stays
# "waiting on you" until the underlying condition clears, and clears
# itself (status=resolved) when it does.
LIVE_ACTION_KIND = "action"
ZOHO_APP_PASSWORD_LEN = 16
STALE_SNAPSHOT_MIN = 30
HEARTBEAT_STALE_MIN = 10


def live_actions(out: Dict[str, Any]) -> List[Dict[str, Any]]:
    """Court-only action items derived from the freshest collected state."""
    actions: List[Dict[str, Any]] = []

    def add(key: str, priority: int, title: str, detail: str,
            link: str = "", link_label: str = "") -> None:
        actions.append({"key": key, "priority": priority, "title": title,
                        "detail": detail, "link": link, "link_label": link_label})

    checks = out.get("checks") or {}
    replies = out.get("replies") or {}
    hb = replies.get("heartbeat") or {}
    plen = int(checks.get("zoho_app_password_len") or 0)

    # 1. Inbound replies: the 5-minute SLA only works when IMAP is on.
    hb_status = hb.get("status")
    hb_age = hb.get("age_min")
    imap_bad = hb_status in ("no_imap", "imap_login_failed", "imap_unreachable", "no_zoho_creds")
    imap_dead = hb_age is not None and hb_age > HEARTBEAT_STALE_MIN and not replies.get("enabled")
    if 0 < plen < ZOHO_APP_PASSWORD_LEN:
        add("live_zoho_app_password", 1,
            f"Zoho app password is {plen} chars; Zoho app passwords are 16",
            "Open https://accounts.zoho.com/home#security/device-specific-password, create "
            "an app password named sincor-imap, and save it as ZOHO_APP_PASSWORD in Railway.",
            "https://accounts.zoho.com/home#security/device-specific-password", "Open Zoho")
    if imap_bad or imap_dead:
        why = f"responder heartbeat says {hb_status}" if imap_bad else \
            "responder has not checked in recently"
        add("live_enable_imap", 1, "Turn on IMAP so replies get answered in 5 minutes",
            f"Zoho Mail Admin Console > Control Panel > Mail Accounts > Email Configuration > "
            f"IMAP/POP > Enable ({why}).",
            "https://mailadmin.zoho.com", "Open Zoho Mail admin")

    # 2. Bounce and complaint tracking.
    if not checks.get("resend_webhook_configured"):
        add("live_resend_webhook", 2, "Connect the Resend webhook (bounce/complaint guard)",
            "Resend > Webhooks > Add: https://getsincor.com/webhooks/resend, then set "
            "RESEND_WEBHOOK_SECRET in Railway.",
            "https://resend.com/webhooks", "Open Resend")

    # 3. Sending capacity.
    mailboxes = int(checks.get("outreach_mailboxes") or 0)
    if mailboxes and mailboxes < 6:
        add("live_more_domains", 3, f"Only {mailboxes} sending mailbox; add 5 more for 1k-2k/day",
            "Buy domains, verify SPF/DKIM/DMARC in Resend, then add mailboxes to "
            "OUTREACH_SENDING_MAILBOXES. The send guard warms each one up automatically.",
            "https://www.namecheap.com/domains/registration/", "Buy domains")

    # 4. Follow-up suppression can't see who replied.
    if checks.get("reply_log_table") is False:
        add("live_reply_log_table", 3, "Production DB has no sales_reply_log table",
            "Follow-ups cannot skip leads who already replied. The table is created on the "
            "first responder run against this DB; otherwise run the migration.",
            "https://getsincor.com/proofs", "")

    # 5. Real money in.
    rev = out.get("revenue") or {}
    pipe = out.get("pipeline") or {}
    treasury = out.get("treasury") or {}
    if not (rev.get("all_time_usd") or 0) > 0:
        warm = [c for c in (pipe.get("conversations") or [])
                if c.get("outcome") not in ("declined", "closed-lost")]
        who = ", ".join((c.get("org") or c.get("email") or "?") for c in warm[:3]) or "none yet"
        add("live_first_sale", 1, "Close the first paying client",
            f"Warm threads: {who}. Unpaid checkouts open: "
            f"{int(rev.get('pending_paypal_orders') or 0)}. The engine keeps the cold list "
            f"and follow-ups running every weekday.",
            "https://getsincor.com/pricing", "Open pricing")
    if treasury.get("usdc") == 0 and treasury.get("eth") == 0:
        add("live_fund_treasury", 4, "Treasury on Base is empty",
            f"Send USDC (Base) to {treasury.get('address') or TREASURY} so settlement payouts "
            f"and agent wallets have funds.", f"https://basescan.org/address/"
            f"{treasury.get('address') or TREASURY}", "View on BaseScan")

    # 6. Engine freshness.
    eng = out.get("engine") or {}
    fresh = eng.get("fresh_minutes")
    if fresh is not None and fresh > STALE_SNAPSHOT_MIN:
        add("live_engine_stale", 2, f"Auction board snapshot is {int(fresh)} min old",
            "The activity engine has not saved a board snapshot recently; check its Railway logs.")

    actions.sort(key=lambda a: (a["priority"], a["key"]))
    return actions


def _approvals_table(conn) -> None:
    with conn.cursor() as cur:
        cur.execute(
            "CREATE TABLE IF NOT EXISTS ceo_approvals ("
            " key TEXT PRIMARY KEY, title TEXT NOT NULL, detail TEXT NOT NULL,"
            " status TEXT NOT NULL DEFAULT 'pending',"
            " created_at TIMESTAMPTZ NOT NULL DEFAULT now(), decided_at TIMESTAMPTZ,"
            " decided_via TEXT)")
        for col, ddl in (("kind", "TEXT DEFAULT 'decision'"),
                         ("priority", "INTEGER DEFAULT 5"),
                         ("link", "TEXT"),
                         ("link_label", "TEXT"),
                         ("last_seen_at", "TIMESTAMPTZ")):
            cur.execute(f"ALTER TABLE ceo_approvals ADD COLUMN IF NOT EXISTS {col} {ddl}")
    conn.commit()


def sync_live_actions(conn, actions: List[Dict[str, Any]]) -> None:
    """Upsert current action items; resolve any live action that cleared.

    A resolved action that comes back is reopened as pending (Court sees
    it again). An action Court acknowledged stays acknowledged until its
    condition clears, then flips to resolved.
    """
    _approvals_table(conn)
    keys = [a["key"] for a in actions]
    with conn.cursor() as cur:
        for a in actions:
            cur.execute(
                "INSERT INTO ceo_approvals(key,title,detail,status,kind,priority,link,"
                "link_label,last_seen_at) VALUES(%s,%s,%s,'pending','action',%s,%s,%s,now())"
                " ON CONFLICT (key) DO UPDATE SET title=EXCLUDED.title,"
                " detail=EXCLUDED.detail, kind='action', priority=EXCLUDED.priority,"
                " link=EXCLUDED.link, link_label=EXCLUDED.link_label, last_seen_at=now(),"
                " status=CASE WHEN ceo_approvals.status IN ('resolved')"
                " THEN 'pending' ELSE ceo_approvals.status END",
                (a["key"], a["title"], a["detail"], a["priority"],
                 a.get("link") or None, a.get("link_label") or None))
        cur.execute(
            "UPDATE ceo_approvals SET status='resolved', decided_at=now()"
            " WHERE kind='action' AND status IN ('pending','acknowledged')"
            " AND NOT (key = ANY(%s))", (keys,))
        resolved = cur.rowcount
    conn.commit()
    if resolved:
        logger.info("[CEO] %d live action(s) resolved", resolved)


# ---------------------------------------------------------------------------
# helpers
# ---------------------------------------------------------------------------

def _db_url() -> str:
    url = (os.environ.get("DATABASE_URL") or "").strip()
    return url.replace("postgresql+psycopg2://", "postgresql://").replace(
        "postgres+psycopg2://", "postgresql://")


def _orders_db_path() -> str:
    path = (os.environ.get("ORDERS_DB_PATH") or "").strip()
    if path:
        return path
    try:
        from sincor2.data_paths import data_dir
        return str(data_dir() / "orders.db")
    except Exception:
        return "data/orders.db"


def _day_start_local(days_ago: int = 0) -> datetime:
    now = datetime.now(LOCAL_TZ)
    d = (now - timedelta(days=days_ago)).date()
    return datetime(d.year, d.month, d.day, tzinfo=LOCAL_TZ)


def _iso(dt: datetime) -> str:
    return dt.astimezone(timezone.utc).isoformat()


def _num(v: Any, default: float = 0.0) -> float:
    try:
        return float(v)
    except (TypeError, ValueError):
        return default


def _epoch(v: Any) -> Optional[float]:
    """Accept epoch seconds, epoch milliseconds, or ISO-8601 text."""
    if v is None:
        return None
    if isinstance(v, (int, float)):
        x = float(v)
    else:
        s = str(v).strip()
        try:
            x = float(s)
        except ValueError:
            try:
                dt = datetime.fromisoformat(s.replace("Z", "+00:00"))
            except ValueError:
                return None
            if dt.tzinfo is None:
                dt = dt.replace(tzinfo=LOCAL_TZ)
            return dt.timestamp()
    return x / 1000.0 if x > 1e11 else x  # milliseconds -> seconds


# ---------------------------------------------------------------------------
# approvals
# ---------------------------------------------------------------------------

def ensure_approvals(conn) -> None:
    _approvals_table(conn)
    with conn.cursor() as cur:
        for a in DEFAULT_APPROVALS:
            cur.execute(
                "INSERT INTO ceo_approvals(key,title,detail,kind,priority)"
                " VALUES(%s,%s,%s,'decision',5)"
                " ON CONFLICT (key) DO NOTHING", (a["key"], a["title"], a["detail"]))
    conn.commit()


def approve(key: str, via: str = "phone") -> Dict[str, Any]:
    """Record Court's go-ahead on one pending item.

    Decisions flip to approved. Live actions flip to acknowledged: Court
    did his part; the item clears (resolved) on its own once the system
    confirms the fix.
    """
    import psycopg2

    conn = psycopg2.connect(_db_url(), connect_timeout=5)
    try:
        ensure_approvals(conn)
        with conn.cursor() as cur:
            cur.execute(
                "UPDATE ceo_approvals SET decided_at=now(), decided_via=%s,"
                " status=CASE WHEN kind='action' THEN 'acknowledged' ELSE 'approved' END"
                " WHERE key=%s AND status='pending'", (via, key))
            changed = cur.rowcount
        conn.commit()
        logger.info("[CEO] approval %s via %s (changed=%s)", key, via, changed)
        return {"key": key, "changed": bool(changed), "via": via}
    finally:
        conn.close()


def _approvals(conn) -> List[Dict[str, Any]]:
    ensure_approvals(conn)
    with conn.cursor() as cur:
        cur.execute(
            "SELECT key,title,detail,status,created_at,decided_at,decided_via,"
            " COALESCE(kind,'decision'), COALESCE(priority,5), link, link_label"
            " FROM ceo_approvals ORDER BY"
            " CASE WHEN status='pending' THEN 0 ELSE 1 END,"
            " COALESCE(priority,5), created_at")
        rows = cur.fetchall()
    return [
        {"key": r[0], "title": r[1], "detail": r[2], "status": r[3],
         "created_at": r[4].isoformat() if r[4] else None,
         "decided_at": r[5].isoformat() if r[5] else None,
         "decided_via": r[6], "kind": r[7], "priority": r[8],
         "link": r[9], "link_label": r[10]}
        for r in rows
    ]


def _responder_heartbeat(conn) -> Dict[str, Any]:
    """Latest sales_reply_responder heartbeat (table written by the poller)."""
    out: Dict[str, Any] = {"status": None, "detail": None, "age_min": None}
    try:
        with conn.cursor() as cur:
            cur.execute("SELECT to_regclass('sales_reply_heartbeat')")
            if cur.fetchone()[0] is None:
                return out
            cur.execute("SELECT status, detail, at FROM sales_reply_heartbeat"
                        " WHERE job='sales_reply_responder'")
            row = cur.fetchone()
        if row:
            at = row[2]
            out.update({"status": row[0], "detail": (row[1] or "")[:200],
                        "age_min": round((datetime.now(timezone.utc) - at).total_seconds() / 60, 1)
                        if at else None})
    except Exception:
        conn.rollback()
    return out


# ---------------------------------------------------------------------------
# auction board
# ---------------------------------------------------------------------------

def _engine_metrics(state: Dict[str, Any], now_ms: int) -> Dict[str, Any]:
    tasks = state.get("tasks") or []
    bids = state.get("bids") or []
    proofs = state.get("proofs") or []
    day_ago = now_ms - 24 * 3600 * 1000
    six_h_ago = now_ms - 6 * 3600 * 1000

    by_state: Dict[str, int] = {}
    for t in tasks:
        s = str(t.get("state") or "?")
        by_state[s] = by_state.get(s, 0) + 1
    queue = sum(by_state.get(s, 0) for s in ("open", "auction", "assigned"))

    posted_6h = sum(1 for t in tasks if (t.get("created_at") or 0) >= six_h_ago)
    settled_6h = sum(1 for p in proofs if (p.get("submitted_at") or p.get("received_at") or 0) >= six_h_ago)

    agents_24h = set()
    for b in bids:
        if (b.get("received_at") or 0) >= day_ago:
            agents_24h.add(b.get("agent_id"))
    for p in proofs:
        if (p.get("submitted_at") or p.get("received_at") or 0) >= day_ago:
            agents_24h.add(p.get("agent_id"))
    agents_24h.discard(None)

    task_created = {t.get("task_id"): t.get("created_at") for t in tasks}
    first_bid: Dict[str, int] = {}
    for b in bids:
        tid = b.get("task_id")
        ts = b.get("received_at") or 0
        if tid and (tid not in first_bid or ts < first_bid[tid]):
            first_bid[tid] = ts

    bid_to_done: List[float] = []
    posted_to_done: List[float] = []
    bid_to_assigned: List[float] = []
    assigned_at = {t.get("task_id"): t.get("assigned_at") for t in tasks}
    for p in proofs:
        ts = p.get("submitted_at") or p.get("received_at") or 0
        if ts < day_ago:
            continue
        tid = p.get("task_id")
        fb = first_bid.get(tid)
        if fb and ts > fb:
            bid_to_done.append((ts - fb) / 60000.0)
        ca = task_created.get(tid)
        if ca and ts > ca:
            posted_to_done.append((ts - ca) / 60000.0)
        aa = assigned_at.get(tid)
        if fb and aa and aa > fb:
            bid_to_assigned.append((aa - fb) / 60000.0)

    def _med(xs):
        return round(median(xs), 1) if xs else None

    return {
        "queue_in_settlement": queue,
        "by_state": by_state,
        "posted_per_hour_6h": round(posted_6h / 6.0, 1),
        "settled_per_hour_6h": round(settled_6h / 6.0, 1),
        "settled_total_on_board": by_state.get("settled", 0),
        "agents_active_24h": len(agents_24h),
        "agents_24h_list": sorted(agents_24h)[:20],
        "minutes_bid_to_assigned_24h": _med(bid_to_assigned),
        "minutes_bid_to_done_24h": _med(bid_to_done),
        "minutes_posted_to_done_24h": _med(posted_to_done),
        "samples_24h": {"bids": len(bid_to_done), "posted": len(posted_to_done),
                        "assigned": len(bid_to_assigned)},
        "board_saved_at": state.get("saved_at"),
    }


# ---------------------------------------------------------------------------
# revenue
# ---------------------------------------------------------------------------
def _revenue_scan(path: str, out: Dict[str, Any], d1: float, d7: float,
                  d30: float) -> None:
    """Add every paid sale found in one sqlite file to `out`."""
    conn = sqlite3.connect(f"file:{path}?mode=ro", uri=True, timeout=5)

    def add(ts_s: Any, usd: float) -> None:
        """Count one paid sale, bucketed by the day it was paid."""
        ts = _epoch(ts_s)
        if ts is None:
            return
        out["all_time_usd"] += usd
        if ts >= d1:
            out["today_usd"] += usd
        if ts >= d7:
            out["last_7_days_usd"] += usd
        if ts >= d30:
            out["last_30_days_usd"] += usd

    try:
        cur = conn.cursor()
        st = os.stat(path)
        db: Dict[str, Any] = {
            "bytes": st.st_size,
            "modified": datetime.fromtimestamp(st.st_mtime, LOCAL_TZ).isoformat()}
        out["orders_db"][os.path.basename(path)] = db
        cur.execute("SELECT name FROM sqlite_master WHERE type='table'")
        tables = {r[0] for r in cur.fetchall()}
        if "paypal_orders" in tables:
            cur.execute(
                "SELECT created_at, captured_cents FROM paypal_orders WHERE status='captured'")
            n = 0
            for ts, cents in cur.fetchall():
                usd = (cents or 0) / 100.0
                add(ts, usd)
                out["paypal_captured_all_time_usd"] += usd
                n += 1
            out["sources"]["paypal_orders_captured"] = \
                out["sources"].get("paypal_orders_captured", 0) + n
            cur.execute(
                "SELECT COUNT(*) FROM paypal_orders WHERE status NOT IN"
                " ('captured','voided','failed','cancelled')")
            out["pending_paypal_orders"] += cur.fetchone()[0]
            cur.execute("SELECT MAX(created_at) FROM paypal_orders WHERE status NOT IN"
                        " ('captured','voided','failed','cancelled')")
            last_open = cur.fetchone()[0]
            last_open_ts = _epoch(last_open)
            if last_open_ts and (out.get("last_open_checkout_at") is None or
                                 last_open_ts > out["last_open_checkout_at"]):
                out["last_open_checkout_at"] = last_open_ts
            cur.execute("SELECT status, COUNT(*), MAX(created_at) FROM paypal_orders"
                        " GROUP BY status")
            db["paypal_status"] = {r[0]: [r[1], r[2]] for r in cur.fetchall()}
        if "payments" in tables:
            q = ("SELECT created_at, amount_display FROM payments WHERE state IN "
                 "(" + ",".join("?" * len(PAID_STATES)) + ")")
            cur.execute(q, PAID_STATES)
            n = 0
            for ts_s, amount in cur.fetchall():
                if _epoch(ts_s) is None:
                    continue
                out["ledger_payments_paid_all_time"] += 1
                add(ts_s, _num(amount))
                n += 1
            out["sources"]["payments_paid"] = out["sources"].get("payments_paid", 0) + n
        if "orders" in tables:
            cur.execute("SELECT payment_status, COUNT(*) FROM orders GROUP BY payment_status")
            db["orders_status"] = {str(r[0] or "").lower(): r[1] for r in cur.fetchall()}
            # Count only paid rows; test and checkout-test orders never count.
            cur.execute("PRAGMA table_info(orders)")
            cols = {r[1] for r in cur.fetchall()}
            where = ["lower(COALESCE(payment_status,'')) IN ('paid','completed','fulfilled','settled')"]
            if "order_type" in cols:
                where.append("lower(COALESCE(order_type,'')) <> 'test'")
            if "customer_email" in cols:
                where.append("lower(customer_email) NOT LIKE '%checkouttest@%'")
                where.append("lower(customer_email) NOT LIKE '%@example.com'")
                where.append("lower(customer_email) NOT LIKE 'paid-p0@%'")
            if "order_id" in cols:
                where.append("lower(COALESCE(order_id,'')) NOT LIKE 'ord\\_test%'")
            cur.execute("SELECT created_at, amount, currency FROM orders WHERE " + " AND ".join(where))
            n = 0
            for ts_s, amount, cur_code in cur.fetchall():
                usd = _num(amount)
                if usd > 0 and (cur_code or "USD").upper() == "USD":
                    if _epoch(ts_s) is None:
                        out["all_time_usd"] += usd  # paid, date unknown
                    else:
                        add(ts_s, usd)
                    n += 1
            out["sources"]["orders_with_amount"] = \
                out["sources"].get("orders_with_amount", 0) + n
        if "platform_checkouts" in tables:
            cur.execute("SELECT status, COUNT(*), SUM(amount_display) FROM platform_checkouts"
                        " GROUP BY status")
            db["platform_checkouts_status"] = {
                str(r[0]): [r[1], round(_num(r[2]), 2)] for r in cur.fetchall()}
    finally:
        conn.close()


def _payment_db_paths(primary: str) -> List[str]:
    """Every sqlite file that can hold paid sales: orders, PayPal, ledger."""
    paths: List[str] = []

    def want(p: Optional[str]) -> None:
        if not p:
            return
        rp = os.path.realpath(p)
        if rp not in {os.path.realpath(x) for x in paths}:
            paths.append(p)

    want(primary)
    d = os.path.dirname(os.path.realpath(primary)) or "."
    for name in ("paypal_orders.db", "payment_ledger.db"):
        want(os.path.join(d, name))
    try:
        for name in sorted(os.listdir(d)):
            if name.endswith(".db") and os.path.isfile(os.path.join(d, name)):
                want(os.path.join(d, name))
    except OSError:
        pass
    return paths


def _revenue(orders_path: str) -> Dict[str, Any]:
    out: Dict[str, Any] = {
        "today_usd": 0.0, "last_7_days_usd": 0.0, "last_30_days_usd": 0.0,
        "all_time_usd": 0.0, "paypal_captured_all_time_usd": 0.0,
        "ledger_payments_paid_all_time": 0, "pending_paypal_orders": 0,
        "last_open_checkout_at": None, "error": None, "sources": {}, "orders_db": {},
    }
    d1 = _day_start_local(0).timestamp()
    d7 = _day_start_local(6).timestamp()
    d30 = _day_start_local(29).timestamp()
    found = 0
    for path in _payment_db_paths(orders_path):
        if not os.path.isfile(path):
            continue
        found += 1
        try:
            _revenue_scan(path, out, d1, d7, d30)
        except sqlite3.Error as err:
            out["error"] = f"{os.path.basename(path)}: {err}"
    if not found:
        out["error"] = "no payment database found"
    for k in ("today_usd", "last_7_days_usd", "last_30_days_usd", "all_time_usd",
              "paypal_captured_all_time_usd"):
        out[k] = round(out[k], 2)
    if out["last_open_checkout_at"]:
        out["last_open_checkout_at"] = datetime.fromtimestamp(
            out["last_open_checkout_at"], LOCAL_TZ).isoformat()
    return out

# ---------------------------------------------------------------------------
# pipeline
# ---------------------------------------------------------------------------

ACTIVE_STAGES = ("replied", "negotiating", "engaged", "interested")


def _pipeline(conn) -> Dict[str, Any]:
    out: Dict[str, Any] = {"leads_total": None, "leads_by_stage": {},
                           "leads_active": None, "conversations": [], "error": None}
    try:
        cur = conn.cursor()
        cur.execute("SELECT stage, COUNT(*) FROM leads GROUP BY stage")
        by_stage = {r[0]: r[1] for r in cur.fetchall()}
        out["leads_by_stage"] = by_stage
        out["leads_total"] = sum(by_stage.values())
        out["leads_active"] = sum(v for k, v in by_stage.items() if k in ACTIVE_STAGES)
        cur.execute(
            "SELECT lead_email, org, subject, direction,"
            " COALESCE(message_at, created_at), outcome"
            " FROM sales_training_examples WHERE lead_email IS NOT NULL"
            " ORDER BY COALESCE(message_at, created_at) DESC NULLS LAST LIMIT 12")
        threads: Dict[str, Dict[str, Any]] = {}
        for email, org, subject, direction, at, outcome in cur.fetchall():
            key = (email or "").lower()
            if key not in threads:
                threads[key] = {"email": email, "org": org, "subject": subject,
                                "last_at": at.astimezone(timezone.utc).isoformat() if hasattr(at, "astimezone") else str(at),
                                "last_direction": direction,
                                "outcome": outcome, "messages": 0}
            threads[key]["messages"] += 1
        out["conversations"] = list(threads.values())
    except Exception as err:  # missing table in a fresh DB
        conn.rollback()
        out["error"] = str(err)[:200]
    return out


# ---------------------------------------------------------------------------
# auto-reply responder status (sales_reply_log from sales_reply_responder)
# ---------------------------------------------------------------------------

def _replies(conn) -> Dict[str, Any]:
    out: Dict[str, Any] = {"replied_7d": 0, "needs_human": [], "blocked": 0,
                           "last_inbound_at": None, "enabled": False, "error": None}
    out["enabled"] = (os.environ.get("REPLY_RESPONDER_ENABLED") or "").lower() == "true"
    try:
        with conn.cursor() as cur:
            cur.execute("SELECT to_regclass('sales_reply_log')")
            if cur.fetchone()[0] is None:
                return out
            cur.execute("SELECT count(*) FROM sales_reply_log WHERE status='replied'"
                        " AND replied_at > now() - interval '7 days'")
            out["replied_7d"] = cur.fetchone()[0]
            cur.execute("SELECT count(*) FROM sales_reply_log WHERE status='blocked'")
            out["blocked"] = cur.fetchone()[0]
            cur.execute("SELECT max(received_at) FROM sales_reply_log")
            at = cur.fetchone()[0]
            out["last_inbound_at"] = at.astimezone(timezone.utc).isoformat() if at else None
            cur.execute("SELECT lead_email, subject, detail, received_at FROM sales_reply_log"
                        " WHERE status IN ('needs_human','draft_failed','smtp_failed')"
                        " ORDER BY received_at DESC LIMIT 5")
            out["needs_human"] = [{"email": r[0], "subject": r[1], "detail": r[2],
                                   "at": r[3].astimezone(timezone.utc).isoformat()}
                                  for r in cur.fetchall()]
    except Exception as err:
        conn.rollback()
        out["error"] = str(err)[:160]
    return out


# ---------------------------------------------------------------------------
# treasury
# ---------------------------------------------------------------------------

_treasury_cache: Dict[str, Any] = {"at": 0.0, "value": None}


def _treasury() -> Dict[str, Any]:
    if time.time() - _treasury_cache["at"] < 300 and _treasury_cache["value"] is not None:
        return _treasury_cache["value"]
    value: Dict[str, Any] = {"eth": None, "usdc": None, "address": TREASURY, "error": None}
    try:
        import httpx

        for rpc in BASE_RPCS:
            try:
                with httpx.Client(timeout=4.0) as client:
                    r = client.post(rpc, json={"jsonrpc": "2.0", "id": 1, "method":
                                     "eth_getBalance", "params": [TREASURY, "latest"]})
                    wei = int(r.json().get("result") or "0x0", 16)
                    data = "0x70a08231" + TREASURY[2:].lower().rjust(64, "0")
                    r2 = client.post(rpc, json={"jsonrpc": "2.0", "id": 2, "method":
                                      "eth_call", "params": [{"to": USDC, "data": data}, "latest"]})
                    usdc = int(r2.json().get("result") or "0x0", 16) / 1e6
                    value.update({"eth": round(wei / 1e18, 6), "usdc": round(usdc, 2)})
                    break
            except Exception:
                continue
        if value["eth"] is None:
            value["error"] = "RPC unreachable"
    except Exception as err:
        value["error"] = str(err)[:120]
    _treasury_cache.update({"at": time.time(), "value": value})
    return value


# ---------------------------------------------------------------------------
# top level
# ---------------------------------------------------------------------------

def collect(orders_path: Optional[str] = None) -> Dict[str, Any]:
    now = datetime.now(LOCAL_TZ)
    out: Dict[str, Any] = {
        "as_of": now.isoformat(),
        "errors": [],
        "approvals": [],
        "replies": None,
        "engine": None,
        "revenue": None,
        "pipeline": None,
        "treasury": None,
        "outreach": None,
        "checks": {},
        "actions": [],
    }
    try:
        import psycopg2

        conn = psycopg2.connect(_db_url(), connect_timeout=5)
    except Exception as err:
        out["errors"].append(f"postgres: {str(err)[:160]}")
        conn = None
    if conn is not None:
        try:
            with conn.cursor() as cur:
                cur.execute(
                    "SELECT run_id, state, saved_at FROM sincor_board_snapshots"
                    " ORDER BY saved_at DESC LIMIT 1")
                row = cur.fetchone()
            if row:
                run_id, raw_state, row_saved = row
                state = json.loads(raw_state) if isinstance(raw_state, str) else raw_state
                saved_ms = int(state.get("saved_at") or 0)
                out["engine"] = _engine_metrics(state, saved_ms or int(time.time() * 1000))
                out["engine"]["fresh_minutes"] = round(
                    (time.time() * 1000 - saved_ms) / 60000.0, 1) if saved_ms else None
                out["engine"]["synthetic_ledger_only"] = True
                out["engine"]["run_id"] = run_id
                out["engine"]["snapshot_saved_utc"] = row_saved.astimezone(timezone.utc).isoformat()
            out["approvals"] = _approvals(conn)
            out["pipeline"] = _pipeline(conn)
            out["replies"] = _replies(conn)
            out["replies"]["heartbeat"] = _responder_heartbeat(conn)
        except Exception as err:
            out["errors"].append(f"postgres read: {str(err)[:160]}")
            conn.rollback()
        finally:
            conn.close()
    out["revenue"] = _revenue(orders_path or _orders_db_path())
    if out["revenue"].get("error"):
        out["errors"].append(out["revenue"]["error"])
    out["treasury"] = _treasury()
    try:
        from sincor2 import outreach_metrics

        out["outreach"] = outreach_metrics.summary()
    except Exception as err:
        out["outreach"] = {"ok": False, "error": str(err)[:120]}
    env = os.environ
    reply_log_table: Optional[bool] = None
    db2 = None
    try:
        import psycopg2 as _pg
        db2 = _pg.connect(_db_url(), connect_timeout=5)
    except Exception:
        db2 = None
    if db2 is not None:
        try:
            with db2.cursor() as cur:
                cur.execute("SELECT to_regclass('sales_reply_log')")
                reply_log_table = cur.fetchone()[0] is not None
        except Exception:
            db2.rollback()
            reply_log_table = None
    out["checks"] = {
        "paypal_rest_configured": bool(env.get("PAYPAL_REST_API_ID") and env.get("PAYPAL_REST_API_SECRET")),
        "outreach_postal_address_set": bool((env.get("SINCOR_POSTAL_ADDRESS") or "").strip()),
        "outreach_enabled": (env.get("OUTREACH_ENABLED") or "").lower() == "true",
        "activity_engine_enabled": (env.get("ACTIVITY_ENGINE_ENABLED") or "").lower() == "true",
        "zoho_app_password_len": len((env.get("ZOHO_APP_PASSWORD") or "").strip()) or None,
        "reply_responder_enabled": (env.get("REPLY_RESPONDER_ENABLED") or "").lower() == "true",
        "resend_webhook_configured": bool((env.get("RESEND_WEBHOOK_SECRET") or "").strip()),
        "outreach_mailboxes": len([m for m in (env.get("OUTREACH_SENDING_MAILBOXES") or "").split(",") if m.strip()]),
        "reply_log_table": reply_log_table,
    }
    out["actions"] = live_actions(out)
    if db2 is not None:
        try:
            sync_live_actions(db2, out["actions"])
            out["approvals"] = _approvals(db2)
        except Exception as err:
            out["errors"].append(f"actions sync: {str(err)[:160]}")
            db2.rollback()
        finally:
            db2.close()
    return out

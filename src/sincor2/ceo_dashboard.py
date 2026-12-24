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
BOARD_RUN_ID = "default"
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
    {"key": "protect_main", "title": "Protect main with required CI checks",
     "detail": "main has no branch protection; merges go through without required checks."},
]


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


# ---------------------------------------------------------------------------
# approvals
# ---------------------------------------------------------------------------

def ensure_approvals(conn) -> None:
    with conn.cursor() as cur:
        cur.execute(
            "CREATE TABLE IF NOT EXISTS ceo_approvals ("
            " key TEXT PRIMARY KEY, title TEXT NOT NULL, detail TEXT NOT NULL,"
            " status TEXT NOT NULL DEFAULT 'pending',"
            " created_at TIMESTAMPTZ NOT NULL DEFAULT now(), decided_at TIMESTAMPTZ,"
            " decided_via TEXT)")
        for a in DEFAULT_APPROVALS:
            cur.execute(
                "INSERT INTO ceo_approvals(key,title,detail) VALUES(%s,%s,%s)"
                " ON CONFLICT (key) DO NOTHING", (a["key"], a["title"], a["detail"]))
    conn.commit()


def approve(key: str, via: str = "phone") -> Dict[str, Any]:
    """Record Court's go-ahead on one pending item."""
    import psycopg2

    conn = psycopg2.connect(_db_url(), connect_timeout=5)
    try:
        ensure_approvals(conn)
        with conn.cursor() as cur:
            cur.execute(
                "UPDATE ceo_approvals SET status='approved', decided_at=now(),"
                " decided_via=%s WHERE key=%s AND status='pending'", (via, key))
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
            "SELECT key,title,detail,status,created_at,decided_at,decided_via"
            " FROM ceo_approvals ORDER BY (status='pending') DESC,"
            " CASE status WHEN 'pending' THEN 0 ELSE 1 END, decided_at DESC NULLS LAST,"
            " created_at")
        rows = cur.fetchall()
    return [
        {"key": r[0], "title": r[1], "detail": r[2], "status": r[3],
         "created_at": r[4].isoformat() if r[4] else None,
         "decided_at": r[5].isoformat() if r[5] else None,
         "decided_via": r[6]}
        for r in rows
    ]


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

def _revenue(orders_path: str) -> Dict[str, Any]:
    out: Dict[str, Any] = {
        "today_usd": 0.0, "last_7_days_usd": 0.0, "last_30_days_usd": 0.0,
        "all_time_usd": 0.0, "paypal_captured_all_time_usd": 0.0,
        "ledger_payments_paid_all_time": 0, "pending_paypal_orders": 0,
        "error": None,
    }
    if not os.path.exists(orders_path):
        out["error"] = "orders database not found"
        return out
    d1 = _day_start_local(0).timestamp()
    d7 = _day_start_local(6).timestamp()
    d30 = _day_start_local(29).timestamp()
    try:
        conn = sqlite3.connect(f"file:{orders_path}?mode=ro", uri=True, timeout=5)
    except sqlite3.Error as err:
        out["error"] = f"orders db unreadable: {err}"
        return out
    try:
        cur = conn.cursor()
        cur.execute("SELECT name FROM sqlite_master WHERE type='table'")
        tables = {r[0] for r in cur.fetchall()}
        if "paypal_orders" in tables:
            cur.execute(
                "SELECT created_at, captured_cents FROM paypal_orders WHERE status='captured'")
            for ts, cents in cur.fetchall():
                usd = (cents or 0) / 100.0
                out["all_time_usd"] += usd
                out["paypal_captured_all_time_usd"] += usd
                if ts >= d1:
                    out["today_usd"] += usd
                if ts >= d7:
                    out["last_7_days_usd"] += usd
                if ts >= d30:
                    out["last_30_days_usd"] += usd
            cur.execute(
                "SELECT COUNT(*) FROM paypal_orders WHERE status NOT IN ('captured','voided','failed','cancelled')")
            out["pending_paypal_orders"] = cur.fetchone()[0]
        if "payments" in tables:
            q = ("SELECT created_at, amount_display FROM payments WHERE state IN "
                 "(" + ",".join("?" * len(PAID_STATES)) + ")")
            cur.execute(q, PAID_STATES)
            for ts_s, amount in cur.fetchall():
                try:
                    ts = datetime.fromisoformat(str(ts_s)).timestamp()
                except ValueError:
                    continue
                usd = _num(amount)
                out["ledger_payments_paid_all_time"] += 1
                out["all_time_usd"] += usd
                if ts >= d1:
                    out["today_usd"] += usd
                if ts >= d7:
                    out["last_7_days_usd"] += usd
                if ts >= d30:
                    out["last_30_days_usd"] += usd
    except sqlite3.Error as err:
        out["error"] = f"orders db query failed: {err}"
    finally:
        conn.close()
    for k in ("today_usd", "last_7_days_usd", "last_30_days_usd", "all_time_usd",
              "paypal_captured_all_time_usd"):
        out[k] = round(out[k], 2)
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
            "SELECT lead_email, org, subject, direction, message_at, outcome"
            " FROM sales_training_examples WHERE lead_email IS NOT NULL"
            " ORDER BY message_at DESC LIMIT 12")
        threads: Dict[str, Dict[str, Any]] = {}
        for email, org, subject, direction, at, outcome in cur.fetchall():
            key = (email or "").lower()
            if key not in threads:
                threads[key] = {"email": email, "org": org, "subject": subject,
                                "last_at": str(at), "last_direction": direction,
                                "outcome": outcome, "messages": 0}
            threads[key]["messages"] += 1
        out["conversations"] = list(threads.values())
    except Exception as err:  # missing table in a fresh DB
        conn.rollback()
        out["error"] = str(err)[:200]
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
        "engine": None,
        "revenue": None,
        "pipeline": None,
        "treasury": None,
        "checks": {},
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
                    "SELECT state FROM sincor_board_snapshots WHERE run_id=%s"
                    " ORDER BY saved_at DESC LIMIT 1", (BOARD_RUN_ID,))
                row = cur.fetchone()
            if row:
                state = json.loads(row[0]) if isinstance(row[0], str) else row[0]
                saved_ms = int(state.get("saved_at") or 0)
                out["engine"] = _engine_metrics(state, saved_ms or int(time.time() * 1000))
                out["engine"]["fresh_minutes"] = round(
                    (time.time() * 1000 - saved_ms) / 60000.0, 1) if saved_ms else None
                out["engine"]["synthetic_ledger_only"] = True
            out["approvals"] = _approvals(conn)
            out["pipeline"] = _pipeline(conn)
        except Exception as err:
            out["errors"].append(f"postgres read: {str(err)[:160]}")
            conn.rollback()
        finally:
            conn.close()
    out["revenue"] = _revenue(orders_path or _orders_db_path())
    if out["revenue"].get("error"):
        out["errors"].append(out["revenue"]["error"])
    out["treasury"] = _treasury()
    env = os.environ
    out["checks"] = {
        "paypal_rest_configured": bool(env.get("PAYPAL_REST_API_ID") and env.get("PAYPAL_REST_API_SECRET")),
        "outreach_postal_address_set": bool((env.get("SINCOR_POSTAL_ADDRESS") or "").strip()),
        "outreach_enabled": (env.get("OUTREACH_ENABLED") or "").lower() == "true",
        "activity_engine_enabled": (env.get("ACTIVITY_ENGINE_ENABLED") or "").lower() == "true",
        "zoho_app_password_len": len((env.get("ZOHO_APP_PASSWORD") or "").strip()) or None,
    }
    return out

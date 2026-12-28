"""Partner program: verification approval, referral splits, payouts.

Implements the design Court restated Dec 27, 2026 (agreed Dec 26):

* Partners never hold money; SINCOR never holds partners' money. The
  buyer pays SINCOR as merchant of record; the partner's 10% share is
  dispatched by rail, never routed through the partner first.
* One level only, flat 10%. No tiers, no override, no second level
  (MLM was dropped by Court; the Dec 25 memo's 15%/20% tiers and
  recruitment override are NOT built — see the Phase 1 audit in
  ~/workspace/org/PARTNER-SPLIT-COMPLIANCE-AND-BUILD-2026-12-27.md).
* A partner earns only after multi-check verification approval. Every
  check result is recorded in the append-only ledger
  (:mod:`sincor2.partner_ledger`).
* x402 rail: the split is computed and dispatched at settlement time.
  Dispatch needs an armed USDC executor, resolved from
  ``SINCOR_PARTNER_PAYOUT_EXECUTOR`` ("module:func"); none is armed by
  default (the codebase's money-out executors are disarmed by design),
  so the payout queues with the reason surfaced — never silent.
* PayPal rail: the split dispatches through PayPal Payouts (PayPal's
  recommended mass-payment mechanism) immediately on capture, gated on
  ``SINCOR_PAYPAL_PAYOUTS_APPROVED`` (Payouts permission) and on the
  REST credentials. While a gate is closed the payout queues with the
  reason recorded and shown on the partner's statement.
* Clawback is by ledger reversal + netting: a reversed sale posts a
  reversal, the partner's balance can go negative, and future
  commissions are netted against the debt before new payouts dispatch.
  (On-chain payouts are irreversible; see the Phase 1 audit.)
* W-9 / tax form gates payout, not approval (Dec 25 memo §4). Paid
  totals are tracked per calendar year and flagged at the 2026 1099
  threshold of $2,000.

Nothing in this module fails silently on a money path: every refusal,
queue, and failure is a ledger event with a reason.
"""
from __future__ import annotations

import importlib
import json
import logging
import os
import re
import secrets
import sqlite3
import threading
import time
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Tuple

from sincor2 import partner_ledger
from sincor2.data_paths import data_dir

log = logging.getLogger(__name__)

PARTNER_SHARE_PCT = 10
PARTNER_TERMS_VERSION = "2026-12-27-v1"
TAX_YEAR_THRESHOLD_CENTS = 200_000  # 2026 1099 threshold: $2,000

# Terms the applicant accepts. The SHA-256 of this text is recorded in
# the ledger at acceptance, so what was agreed is provable later.
PARTNER_TERMS_TEXT = """SINCOR Partner Program Terms (version 2026-12-27-v1)

1. Share. An approved partner earns 10% of the gross amount of a sale
   that is attributed to the partner's referral code. One level only:
   no commission is paid on sales attributed to any other partner.
2. Attribution. A sale is attributed when the buyer enters the
   partner's referral code at checkout. The first code entered for a
   sale governs; codes cannot be applied or swapped after checkout.
3. Approval. Earning starts only after SINCOR approves the application.
   Approval runs verification checks, including identity completeness,
   duplicate screening, sanctions screening, and payout-destination
   checks. Approval may be revoked for fraud or terms violations.
4. No cost. Joining and remaining in the program costs nothing. No
   purchase, deposit, or inventory is ever required.
5. No earnings guarantee. Past or hypothetical figures are not a
   promise of earnings. Commissions exist only on real, settled sales.
6. Payouts. On the USDC (x402) rail the partner share is dispatched at
   settlement. On the PayPal rail the share is dispatched through
   PayPal Payouts as soon as the captured payment clears SINCOR's
   payout gates. A payout may be queued when a rail gate is closed;
   the queue reason is shown on the partner's statement.
7. Tax form. A payout is not released until SINCOR holds the partner's
   tax form (W-9 or equivalent). Approval alone does not make a
   partner payable.
8. Reversals. If a sale is refunded, charged back, or reversed, the
   partner share for that sale is reversed in the partner ledger. A
   negative balance is a debt to SINCOR and is netted against future
   commissions before further payouts are released.
9. Money handling. Partners never receive or forward buyer funds.
   SINCOR is the merchant of record on every sale.
"""

_TERMS_HASH = None


def terms_hash() -> str:
    global _TERMS_HASH
    if _TERMS_HASH is None:
        import hashlib
        _TERMS_HASH = hashlib.sha256(
            PARTNER_TERMS_TEXT.encode("utf-8")).hexdigest()
    return _TERMS_HASH


_SCHEMA = """
CREATE TABLE IF NOT EXISTS partners (
    partner_id TEXT PRIMARY KEY,
    application_id INTEGER,
    email TEXT NOT NULL UNIQUE,
    full_name TEXT NOT NULL DEFAULT '',
    company TEXT NOT NULL DEFAULT '',
    code TEXT NOT NULL UNIQUE,
    status TEXT NOT NULL DEFAULT 'applied',
    payout_cadence TEXT NOT NULL DEFAULT 'instant',
    payout_email TEXT NOT NULL DEFAULT '',
    wallet_address TEXT NOT NULL DEFAULT '',
    tax_form_status TEXT NOT NULL DEFAULT 'missing',
    terms_version TEXT NOT NULL DEFAULT '',
    created_at REAL NOT NULL,
    updated_at REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS partner_payouts (
    payout_id TEXT PRIMARY KEY,
    partner_id TEXT NOT NULL,
    sale_ref TEXT NOT NULL UNIQUE,
    rail TEXT NOT NULL,
    amount_cents INTEGER NOT NULL,
    status TEXT NOT NULL DEFAULT 'queued',
    queue_reason TEXT NOT NULL DEFAULT '',
    rail_ref TEXT NOT NULL DEFAULT '',
    attempts INTEGER NOT NULL DEFAULT 0,
    created_at REAL NOT NULL,
    updated_at REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_partner_payouts_partner
    ON partner_payouts(partner_id, status);
"""

_lock = threading.Lock()
_CODE_ALPHABET = "ABCDEFGHJKMNPQRSTUVWXYZ23456789"  # no ambiguous glyphs


def program_db_path() -> Path:
    return partner_ledger.ledger_db_path()


def _connect() -> sqlite3.Connection:
    path = program_db_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(path), timeout=30.0)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA busy_timeout=30000")
    conn.executescript(_SCHEMA)
    return conn


def _new_code(conn: sqlite3.Connection) -> str:
    for _ in range(64):
        code = "SIN-" + "".join(secrets.choice(_CODE_ALPHABET)
                                 for _ in range(6))
        if conn.execute("SELECT 1 FROM partners WHERE code = ?",
                        (code,)).fetchone() is None:
            return code
    raise RuntimeError("could not allocate a partner code")


def _partner_row(row: Optional[sqlite3.Row]) -> Optional[Dict[str, Any]]:
    return dict(row) if row is not None else None


# --------------------------------------------------------------------------
# Registration + verification checks
# --------------------------------------------------------------------------

def register_application(*, application_id: Optional[int], email: str,
                         full_name: str, company: str,
                         payout_email: str = "",
                         wallet_address: str = "",
                         terms_accepted: bool = False,
                         payouts_opt_in: bool = False,
                         sanctions_attested: bool = False,
                         payout_cadence: str = "instant") -> Dict[str, Any]:
    """Register an application in the partner registry + ledger.

    Idempotent on email: a repeat application returns the existing
    partner record. The application payload is kept on the partner row
    (``_application`` key) so verification checks can run later without
    re-reading the Postgres application store.
    """
    email = (email or "").strip().lower()
    now = time.time()
    with _lock:
        conn = _connect()
        try:
            existing = conn.execute(
                "SELECT * FROM partners WHERE email = ?", (email,)
            ).fetchone()
            if existing is not None:
                return _partner_row(existing)
            code = _new_code(conn)
            partner_id = "prt_" + secrets.token_hex(8)
            cadence = "monthly" if payout_cadence == "monthly" else "instant"
            conn.execute(
                "INSERT INTO partners (partner_id, application_id, email,"
                " full_name, company, code, status, payout_cadence,"
                " payout_email, wallet_address, tax_form_status,"
                " terms_version, created_at, updated_at)"
                " VALUES (?, ?, ?, ?, ?, ?, 'applied', ?, ?, ?, 'missing',"
                " ?, ?, ?)",
                (partner_id, application_id, email, full_name or "",
                 company or "", code, cadence, (payout_email or "").strip(),
                 (wallet_address or "").strip(),
                 PARTNER_TERMS_VERSION if terms_accepted else "",
                 now, now),
            )
            conn.commit()
        finally:
            conn.close()
    partner_ledger.append_event(
        "application_received", partner_id=partner_id,
        payload={
            "application_id": application_id, "email": email,
            "full_name": full_name, "company": company,
            "referral_code": code, "payout_cadence": cadence,
            "terms_accepted": bool(terms_accepted),
            "terms_version": PARTNER_TERMS_VERSION if terms_accepted else "",
            "terms_hash": terms_hash() if terms_accepted else "",
            "payouts_opt_in": bool(payouts_opt_in),
            "sanctions_attested": bool(sanctions_attested),
            "has_payout_email": bool(payout_email),
            "has_wallet": bool(wallet_address),
        })
    partner_ledger.append_event(
        "referral_code_issued", partner_id=partner_id,
        payload={"referral_code": code})
    return get_partner(partner_id) or {}


def get_partner(partner_id: str) -> Optional[Dict[str, Any]]:
    conn = _connect()
    try:
        return _partner_row(conn.execute(
            "SELECT * FROM partners WHERE partner_id = ?",
            (partner_id,)).fetchone())
    finally:
        conn.close()


def get_partner_by_code(code: str) -> Optional[Dict[str, Any]]:
    conn = _connect()
    try:
        return _partner_row(conn.execute(
            "SELECT * FROM partners WHERE code = ?",
            ((code or "").strip().upper(),)).fetchone())
    finally:
        conn.close()


def get_partner_by_email(email: str) -> Optional[Dict[str, Any]]:
    conn = _connect()
    try:
        return _partner_row(conn.execute(
            "SELECT * FROM partners WHERE email = ?",
            ((email or "").strip().lower(),)).fetchone())
    finally:
        conn.close()


def list_partners() -> List[Dict[str, Any]]:
    conn = _connect()
    try:
        return [dict(r) for r in conn.execute(
            "SELECT * FROM partners ORDER BY created_at ASC")]
    finally:
        conn.close()


def update_payout_profile(partner_id: str, *,
                          payout_email: Optional[str] = None,
                          wallet_address: Optional[str] = None
                          ) -> Optional[Dict[str, Any]]:
    """Update only the fields explicitly provided (None = leave as-is).

    The new destination values are recorded in the ledger event, so the
    accountability record shows exactly where payouts were pointed at
    any point in time (oversight finding, Dec 27).
    """
    with _lock:
        conn = _connect()
        try:
            row = conn.execute(
                "SELECT * FROM partners WHERE partner_id = ?",
                (partner_id,)).fetchone()
            if row is None:
                return None
            new_email = row["payout_email"] if payout_email is None \
                else payout_email.strip()
            new_wallet = row["wallet_address"] if wallet_address is None \
                else wallet_address.strip()
            conn.execute(
                "UPDATE partners SET payout_email = ?, wallet_address = ?,"
                " updated_at = ? WHERE partner_id = ?",
                (new_email, new_wallet, time.time(), partner_id))
            conn.commit()
        finally:
            conn.close()
    partner_ledger.append_event(
        "payout_profile_updated", partner_id=partner_id,
        payload={"payout_email": new_email, "wallet_address": new_wallet})
    return get_partner(partner_id)


def record_tax_form(partner_id: str, *, form: str = "W-9") -> Optional[Dict[str, Any]]:
    with _lock:
        conn = _connect()
        try:
            row = conn.execute(
                "SELECT * FROM partners WHERE partner_id = ?",
                (partner_id,)).fetchone()
            if row is None:
                return None
            conn.execute(
                "UPDATE partners SET tax_form_status = 'on_file',"
                " updated_at = ? WHERE partner_id = ?",
                (time.time(), partner_id))
            conn.commit()
        finally:
            conn.close()
    partner_ledger.append_event(
        "tax_form_recorded", partner_id=partner_id, payload={"form": form})
    # A recorded tax form can unblock queued payouts for this partner.
    for payout in list_payouts(partner_id=partner_id, status="queued"):
        if payout["queue_reason"] == "tax_form_missing":
            dispatch_payout(payout["payout_id"])
    return get_partner(partner_id)


# --- screening -----------------------------------------------------------

def _ofac_result_to_screen(result: Any) -> str:
    """Map an OFAC oracle PluginResult to the screener contract.

    The oracle screeners (``sincor2.defi.ofac_sdn.screen_legal_name`` /
    ``screen_wallet_address``) return a PluginResult whose ``verdict``
    is a compliance Verdict: PASS -> "clear", FAIL -> "flagged", and
    anything else (STALE, REFER, a missing verdict) -> "unknown" —
    never a pass on an unproven screen (fail-closed).
    """
    verdict = getattr(result, "verdict", result)
    value = str(getattr(verdict, "value", verdict)).upper()
    return {"PASS": "clear", "FAIL": "flagged"}.get(value, "unknown")


def _default_screener(name: str, wallet: str) -> Dict[str, str]:
    """OFAC screen via the vendored SDN oracle. Fail-closed."""
    try:
        from sincor2.defi.ofac_sdn import build_ofac_oracle
        oracle = build_ofac_oracle()
    except Exception as exc:  # pragma: no cover - environment dependent
        return {"name": "unknown", "wallet": "unknown",
                "detail": f"oracle unavailable: {exc}"}
    out: Dict[str, str] = {"name": "unknown", "wallet": "unknown",
                           "detail": ""}
    try:
        from sincor2.defi.ofac_sdn import screen_legal_name
        result = screen_legal_name(oracle, name or "")
        out["name"] = _ofac_result_to_screen(result)
        if out["name"] == "unknown":
            out["detail"] = (f"name screen inconclusive: "
                             f"{getattr(result, 'detail', '')}".strip())
    except Exception as exc:
        out["detail"] = f"name screen error: {exc}"
    if wallet:
        try:
            from sincor2.defi.ofac_sdn import screen_wallet_address
            result = screen_wallet_address(oracle, wallet)
            out["wallet"] = _ofac_result_to_screen(result)
            if out["wallet"] == "unknown":
                out["detail"] += (f" wallet screen inconclusive: "
                                  f"{getattr(result, 'detail', '')}".strip())
        except Exception as exc:
            out["detail"] += f" wallet screen error: {exc}"
    return out


_screener: Callable[[str, str], Dict[str, str]] = _default_screener


def set_screener(fn: Optional[Callable[[str, str], Dict[str, str]]]) -> None:
    """Test seam: replace the OFAC screener (None restores the default)."""
    global _screener
    _screener = fn or _default_screener


# Checks that must pass before approval. tax_form_on_file is recorded
# but deliberately NOT in this list: it gates payout, not approval.
BLOCKING_CHECKS = (
    "application_complete",
    "no_duplicate_partner",
    "terms_accepted",
    "payouts_opt_in",
    "ofac_name_screen",
    "ofac_wallet_screen",
    "payout_destination",
)


def run_verification_checks(partner_id: str, *,
                            application: Optional[Dict[str, Any]] = None
                            ) -> Dict[str, Any]:
    """Run every verification check now; record each in the ledger.

    ``application`` carries the original application payload (terms /
    opt-in attestations live in the application_received ledger event;
    passing it explicitly lets the admin re-run checks for applications
    imported from the Postgres store).
    """
    partner = get_partner(partner_id)
    if partner is None:
        return {"ok": False, "error": "unknown partner"}
    app_event = None
    for ev in partner_ledger.list_events(partner_id=partner_id, limit=50):
        if ev["event_type"] == "application_received":
            app_event = ev["payload"]
            break
    app = application or app_event or {}
    results: Dict[str, Dict[str, Any]] = {}

    def record(check: str, result: str, detail: str = "") -> None:
        results[check] = {"result": result, "detail": detail}
        partner_ledger.append_event(
            "verification_check", partner_id=partner_id,
            payload={"check": check, "result": result, "detail": detail})

    complete = bool(partner["full_name"] and partner["company"]
                    and partner["email"])
    record("application_complete", "pass" if complete else "fail",
           "" if complete else "name, company, or email missing")

    conn = _connect()
    try:
        dupes = conn.execute(
            "SELECT COUNT(*) AS n FROM partners WHERE email = ?"
            " AND partner_id != ?",
            (partner["email"], partner_id)).fetchone()["n"]
    finally:
        conn.close()
    record("no_duplicate_partner", "pass" if dupes == 0 else "fail",
           "" if dupes == 0 else "another partner record holds this email")

    terms_ok = bool(app.get("terms_accepted")) and \
        app.get("terms_version", PARTNER_TERMS_VERSION) == PARTNER_TERMS_VERSION
    record("terms_accepted", "pass" if terms_ok else "fail",
           "" if terms_ok else "current program terms not accepted")

    opt_in = bool(app.get("payouts_opt_in"))
    record("payouts_opt_in", "pass" if opt_in else "fail",
           "" if opt_in else "partner has not opted in to rail payouts")

    screen = _screener(partner["full_name"], partner["wallet_address"])
    record("ofac_name_screen",
           {"clear": "pass", "flagged": "fail"}.get(
               screen.get("name", "unknown"), "pending"),
           screen.get("detail", "") if screen.get("name") != "clear" else "")
    if partner["wallet_address"]:
        record("ofac_wallet_screen",
               {"clear": "pass", "flagged": "fail"}.get(
                   screen.get("wallet", "unknown"), "pending"),
               screen.get("detail", "")
               if screen.get("wallet") != "clear" else "")
    else:
        record("ofac_wallet_screen", "pass",
               "no wallet on file; wallet payouts disabled until one is "
               "provided and screened")

    has_dest = bool(partner["payout_email"] or partner["wallet_address"])
    record("payout_destination", "pass" if has_dest else "fail",
           "" if has_dest else "no payout email or wallet on file")

    tax_on_file = partner["tax_form_status"] == "on_file"
    record("tax_form_on_file", "pass" if tax_on_file else "fail",
           "" if tax_on_file else
           "no tax form on file; payouts queue until one is recorded")

    blocking = {k: v for k, v in results.items() if k in BLOCKING_CHECKS}
    all_pass = all(v["result"] == "pass" for v in blocking.values())
    any_fail = any(v["result"] == "fail" for v in blocking.values())
    new_status = "approved" if all_pass else (
        "checks_pending" if not any_fail else partner["status"])
    if partner["status"] not in ("approved", "rejected", "suspended"):
        _set_status(partner_id, "approved" if all_pass else "checks_pending")
    return {"ok": True, "all_blocking_pass": all_pass,
            "checks": results, "status": get_partner(partner_id)["status"]}


def _set_status(partner_id: str, status: str) -> None:
    with _lock:
        conn = _connect()
        try:
            conn.execute(
                "UPDATE partners SET status = ?, updated_at = ?"
                " WHERE partner_id = ?",
                (status, time.time(), partner_id))
            conn.commit()
        finally:
            conn.close()


def approve_partner(partner_id: str, *, by: str = "admin",
                    reinstate: bool = False) -> Dict[str, Any]:
    """Approve only if every blocking check passes on a fresh run.

    A rejected or suspended partner is NOT re-approved by the ordinary
    approve path (oversight finding, Dec 27): reinstatement is an
    explicit, separately recorded action (``reinstate=True``).
    """
    partner = get_partner(partner_id)
    if partner is None:
        return {"ok": False, "error": "unknown partner"}
    if partner["status"] in ("rejected", "suspended") and not reinstate:
        return {"ok": False,
                "error": f"partner is {partner['status']}; reinstatement "
                         "must be explicit (reinstate=True)"}
    outcome = run_verification_checks(partner_id)
    if not outcome.get("ok"):
        return outcome
    if not outcome["all_blocking_pass"]:
        return {"ok": False, "error": "blocking checks have not all passed",
                "checks": outcome["checks"]}
    _set_status(partner_id, "approved")
    partner_ledger.append_event(
        "partner_approved", partner_id=partner_id,
        payload={"by": by, "reinstate": bool(reinstate)})
    return {"ok": True, "partner": get_partner(partner_id)}


def suspend_partner(partner_id: str, *, by: str = "admin",
                    reason: str = "") -> Dict[str, Any]:
    """Freeze a partner: no new splits, and queued payouts stop
    (dispatch refuses any partner whose status is not 'approved')."""
    if get_partner(partner_id) is None:
        return {"ok": False, "error": "unknown partner"}
    _set_status(partner_id, "suspended")
    partner_ledger.append_event(
        "partner_suspended", partner_id=partner_id,
        payload={"by": by, "reason": reason})
    return {"ok": True, "partner": get_partner(partner_id)}


def reject_partner(partner_id: str, *, by: str = "admin",
                   reason: str = "") -> Dict[str, Any]:
    if get_partner(partner_id) is None:
        return {"ok": False, "error": "unknown partner"}
    _set_status(partner_id, "rejected")
    partner_ledger.append_event(
        "partner_rejected", partner_id=partner_id,
        payload={"by": by, "reason": reason})
    return {"ok": True, "partner": get_partner(partner_id)}


# --------------------------------------------------------------------------
# Split computation + payout dispatch
# --------------------------------------------------------------------------

def _same_operator(a: str, b: str) -> bool:
    try:
        from sincor2.revenue_pipeline import _same_operator as _so
        return bool(_so(a or "", b or ""))
    except Exception:
        return (a or "").strip().lower() == (b or "").strip().lower() and bool(a)


def list_payouts(*, partner_id: Optional[str] = None,
                 status: Optional[str] = None) -> List[Dict[str, Any]]:
    conn = _connect()
    try:
        sql = "SELECT * FROM partner_payouts"
        clauses, params = [], []
        if partner_id is not None:
            clauses.append("partner_id = ?")
            params.append(partner_id)
        if status is not None:
            clauses.append("status = ?")
            params.append(status)
        if clauses:
            sql += " WHERE " + " AND ".join(clauses)
        sql += " ORDER BY created_at ASC"
        return [dict(r) for r in conn.execute(sql, params)]
    finally:
        conn.close()


def _get_payout(payout_id: str) -> Optional[Dict[str, Any]]:
    conn = _connect()
    try:
        row = conn.execute(
            "SELECT * FROM partner_payouts WHERE payout_id = ?",
            (payout_id,)).fetchone()
        return dict(row) if row is not None else None
    finally:
        conn.close()


def partner_balance_cents(partner_id: str) -> int:
    """Net ledger balance: splits + netting credits − reversals −
    confirmed payouts. Negative means the partner owes SINCOR.

    Split events are deduped by sale_ref: one sale can only ever count
    once toward spending power, even if a duplicate split event were
    somehow written (defense in depth; reconcile() flags duplicates).
    """
    balance = 0
    seen_splits = set()
    for ev in partner_ledger.list_all_events(partner_id=partner_id):
        payload = ev["payload"]
        if ev["event_type"] == "split_computed":
            if ev["sale_ref"] in seen_splits:
                continue
            seen_splits.add(ev["sale_ref"])
            balance += int(payload.get("partner_share_cents", 0))
        elif ev["event_type"] == "clawback_netted":
            balance += int(payload.get("amount_cents", 0))
        elif ev["event_type"] == "sale_reversed":
            balance -= int(payload.get("partner_share_cents", 0))
        elif ev["event_type"] == "payout_confirmed":
            balance -= int(payload.get("amount_cents", 0))
    return balance


def on_sale_settled(*, rail: str, sale_ref: str, gross_cents: int,
                    partner_code: str = "", buyer_email: str = "",
                    payer_wallet: str = "",
                    rail_ref: str = "") -> Dict[str, Any]:
    """Compute the split for one settled sale and queue/dispatch it.

    Idempotent on ``sale_ref``, atomically: the payout row (UNIQUE on
    sale_ref) is inserted under the module lock BEFORE any ledger event
    is appended, so a crash or a racing second call can never produce a
    second split event for the same sale — the balance that gates
    payouts cannot be inflated (oversight finding, Dec 27). A crash
    between the insert and the event appends leaves a payout row with
    no split events, which reconcile() flags (fail-visible, and the
    balance understates rather than overstates).

    A split is created ONLY for an approved partner; every other
    outcome is recorded as a ``sale_attribution_failed`` event with the
    reason. Self-referral is blocked on buyer email matching the
    partner's account OR payout email, and on the payer wallet matching
    the partner's payout wallet.
    """
    if not sale_ref or int(gross_cents) <= 0:
        return {"ok": False, "error": "sale_ref and positive gross required"}
    code = (partner_code or "").strip().upper()
    if not code:
        return {"ok": True, "split": None,
                "reason": "no partner code on the sale"}

    partner = get_partner_by_code(code)

    def fail(reason: str, pid: str = "") -> Dict[str, Any]:
        partner_ledger.append_event(
            "sale_attribution_failed", partner_id=pid, sale_ref=sale_ref,
            payload={"reason": reason, "rail": rail, "code": code,
                     "gross_cents": int(gross_cents)})
        return {"ok": True, "split": None, "reason": reason}

    if partner is None:
        return fail("unknown_partner_code")
    if partner["status"] != "approved":
        return fail(f"partner_not_approved:{partner['status']}",
                    partner["partner_id"])
    if buyer_email and (_same_operator(buyer_email, partner["email"])
                        or _same_operator(buyer_email,
                                          partner["payout_email"])):
        return fail("self_referral_blocked", partner["partner_id"])
    if payer_wallet and partner["wallet_address"] and \
            payer_wallet.strip().lower() == \
            partner["wallet_address"].strip().lower():
        return fail("self_referral_blocked", partner["partner_id"])

    partner_id = partner["partner_id"]
    gross = int(gross_cents)
    share = gross * PARTNER_SHARE_PCT // 100
    payout_id = "pay_" + secrets.token_hex(10)
    now = time.time()
    with _lock:
        conn = _connect()
        try:
            existing = conn.execute(
                "SELECT * FROM partner_payouts WHERE sale_ref = ?",
                (sale_ref,)).fetchone()
            if existing is not None:
                return {"ok": True, "duplicate": True,
                        "payout": dict(existing)}
            conn.execute(
                "INSERT INTO partner_payouts (payout_id, partner_id,"
                " sale_ref, rail, amount_cents, status, queue_reason,"
                " created_at, updated_at)"
                " VALUES (?, ?, ?, ?, ?, 'queued', '', ?, ?)",
                (payout_id, partner_id, sale_ref, rail, share, now, now))
            conn.commit()
        finally:
            conn.close()
    partner_ledger.append_event(
        "sale_attributed", partner_id=partner_id, sale_ref=sale_ref,
        payload={"rail": rail, "code": code, "gross_cents": gross,
                 "buyer_email": buyer_email, "rail_ref": rail_ref})
    partner_ledger.append_event(
        "split_computed", partner_id=partner_id, sale_ref=sale_ref,
        payload={"rail": rail, "gross_cents": gross,
                 "partner_share_cents": share,
                 "sincor_share_cents": gross - share,
                 "share_pct": PARTNER_SHARE_PCT})
    dispatch = dispatch_payout(payout_id)
    return {"ok": True, "split": {"partner_share_cents": share,
                                  "sincor_share_cents": gross - share},
            "payout": dispatch.get("payout") or _get_payout(payout_id)}


def _queue_payout(payout_id: str, reason: str, partner_id: str,
                  sale_ref: str) -> Dict[str, Any]:
    with _lock:
        conn = _connect()
        try:
            conn.execute(
                "UPDATE partner_payouts SET status = 'queued',"
                " queue_reason = ?, updated_at = ? WHERE payout_id = ?",
                (reason, time.time(), payout_id))
            conn.commit()
        finally:
            conn.close()
    partner_ledger.append_event(
        "payout_queued", partner_id=partner_id, sale_ref=sale_ref,
        payload={"payout_id": payout_id, "reason": reason})
    return {"ok": True, "payout": _get_payout(payout_id)}


def paypal_payouts_gate() -> Tuple[bool, str]:
    """(open, reason) for the PayPal Payouts rail."""
    if os.environ.get("SINCOR_PAYPAL_PAYOUTS_APPROVED", "").strip() != "1":
        return False, "paypal_payouts_permission_unconfirmed"
    if not (os.environ.get("PAYPAL_REST_API_ID", "").strip()
            and os.environ.get("PAYPAL_REST_API_SECRET", "").strip()):
        return False, "paypal_not_configured"
    return True, ""


_paypal_client_factory: Optional[Callable[[], Any]] = None


def set_paypal_client_factory(fn: Optional[Callable[[], Any]]) -> None:
    """Test seam: inject a fake PayPal client (None restores default)."""
    global _paypal_client_factory
    _paypal_client_factory = fn


def _paypal_client() -> Any:
    if _paypal_client_factory is not None:
        return _paypal_client_factory()
    from sincor2.paypal_checkout import PayPalClient
    return PayPalClient()


_x402_executor: Optional[Callable[..., Dict[str, Any]]] = None


def set_x402_executor(fn: Optional[Callable[..., Dict[str, Any]]]) -> None:
    """Test seam: inject an x402 payout executor (None restores env)."""
    global _x402_executor
    _x402_executor = fn


def _resolve_x402_executor() -> Optional[Callable[..., Dict[str, Any]]]:
    if _x402_executor is not None:
        return _x402_executor
    spec = os.environ.get("SINCOR_PARTNER_PAYOUT_EXECUTOR", "").strip()
    if not spec or ":" not in spec:
        return None
    module_name, func_name = spec.rsplit(":", 1)
    try:
        module = importlib.import_module(module_name)
        fn = getattr(module, func_name)
        return fn if callable(fn) else None
    except Exception:
        log.warning("partner payout executor %r could not be loaded", spec)
        return None


_STALE_DISPATCH_SECONDS = 900


def dispatch_payout(payout_id: str, *,
                    ignore_cadence: bool = False) -> Dict[str, Any]:
    """Attempt to dispatch one queued payout; queue with reason if gated.

    The queued -> dispatching transition is claimed atomically, so two
    concurrent dispatches of the same payout cannot both reach the rail:
    a payout can never double-pay. A failed payout can be re-dispatched
    (it returns to queued first, with the retry recorded); a payout
    stuck in 'dispatching' past the staleness window is reclaimed the
    same way. A payout whose partner is not currently APPROVED never
    dispatches — rejection or suspension stops money already in the
    queue (oversight finding, Dec 27).

    ``ignore_cadence`` is for the admin monthly run only: it lets a
    monthly-cadence partner's queued payouts dispatch without mutating
    the partner's cadence setting.
    """
    payout = _get_payout(payout_id)
    if payout is None:
        return {"ok": False, "error": "unknown payout"}
    if payout["status"] == "confirmed":
        return {"ok": True, "payout": payout}
    if payout["status"] == "submitted":
        return refresh_payout(payout_id)
    if payout["status"] in ("failed", "dispatching"):
        stale = payout["status"] == "failed" or \
            (time.time() - float(payout["updated_at"])
             > _STALE_DISPATCH_SECONDS)
        if not stale:
            return {"ok": True, "payout": payout}
        with _lock:
            conn = _connect()
            try:
                cur = conn.execute(
                    "UPDATE partner_payouts SET status = 'queued',"
                    " queue_reason = 'retry_after_failure', updated_at = ?"
                    " WHERE payout_id = ? AND status = ?",
                    (time.time(), payout_id, payout["status"]))
                conn.commit()
                reclaimed = cur.rowcount == 1
            finally:
                conn.close()
        if not reclaimed:
            return {"ok": True, "payout": _get_payout(payout_id)}
        partner_ledger.append_event(
            "payout_queued", partner_id=payout["partner_id"],
            sale_ref=payout["sale_ref"],
            payload={"payout_id": payout_id,
                     "reason": "retry_after_failure"})
        payout = _get_payout(payout_id)
    partner = get_partner(payout["partner_id"])
    if partner is None:
        return {"ok": False, "error": "unknown partner"}
    partner_id, sale_ref = partner["partner_id"], payout["sale_ref"]

    if partner["status"] != "approved":
        return _queue_payout(
            payout_id, f"partner_not_approved:{partner['status']}",
            partner_id, sale_ref)
    if partner["tax_form_status"] != "on_file":
        return _queue_payout(payout_id, "tax_form_missing",
                             partner_id, sale_ref)
    if partner["payout_cadence"] == "monthly" and not ignore_cadence:
        return _queue_payout(payout_id, "monthly_cadence",
                             partner_id, sale_ref)
    if partner_balance_cents(partner_id) < payout["amount_cents"]:
        return _queue_payout(payout_id, "balance_netted_against_reversals",
                             partner_id, sale_ref)

    # Payout-time sanctions screen, both rails (audit §8): the legal
    # name must screen clear, and a wallet on file must screen clear.
    # Fail-closed: an incomplete screen queues, never passes.
    screen = _screener(partner["full_name"], partner["wallet_address"])
    if screen.get("name") == "flagged" or \
            (partner["wallet_address"]
             and screen.get("wallet") == "flagged"):
        return _queue_payout(payout_id, "ofac_flagged",
                             partner_id, sale_ref)
    if screen.get("name") != "clear" or \
            (partner["wallet_address"]
             and screen.get("wallet") != "clear"):
        return _queue_payout(payout_id, "ofac_screen_pending",
                             partner_id, sale_ref)

    if payout["rail"] == "paypal":
        gate_open, reason = paypal_payouts_gate()
        if not gate_open:
            return _queue_payout(payout_id, reason, partner_id, sale_ref)
        if not partner["payout_email"]:
            return _queue_payout(payout_id, "no_payout_destination",
                                 partner_id, sale_ref)
    elif payout["rail"] == "x402":
        if not partner["wallet_address"]:
            return _queue_payout(payout_id, "no_payout_destination",
                                 partner_id, sale_ref)
        if _resolve_x402_executor() is None:
            return _queue_payout(payout_id, "x402_executor_not_configured",
                                 partner_id, sale_ref)
    else:
        return _queue_payout(payout_id, f"unknown_rail:{payout['rail']}",
                             partner_id, sale_ref)

    # Atomic claim: exactly one dispatcher proceeds past this point.
    with _lock:
        conn = _connect()
        try:
            cur = conn.execute(
                "UPDATE partner_payouts SET status = 'dispatching',"
                " attempts = attempts + 1, updated_at = ?"
                " WHERE payout_id = ? AND status = 'queued'",
                (time.time(), payout_id))
            conn.commit()
            claimed = cur.rowcount == 1
        finally:
            conn.close()
    if not claimed:
        return {"ok": True, "payout": _get_payout(payout_id)}
    partner_ledger.append_event(
        "payout_attempted", partner_id=partner_id, sale_ref=sale_ref,
        payload={"payout_id": payout_id, "rail": payout["rail"],
                 "amount_cents": payout["amount_cents"]})

    try:
        if payout["rail"] == "paypal":
            rail_ref, batch_status = _dispatch_paypal(partner, payout)
        else:
            rail_ref, batch_status = _dispatch_x402(partner, payout), "SUCCESS"
    except Exception as exc:
        with _lock:
            conn = _connect()
            try:
                conn.execute(
                    "UPDATE partner_payouts SET status = 'failed',"
                    " queue_reason = ?, updated_at = ? WHERE payout_id = ?",
                    (f"dispatch_error: {exc}"[:200], time.time(), payout_id))
                conn.commit()
            finally:
                conn.close()
        partner_ledger.append_event(
            "payout_failed", partner_id=partner_id, sale_ref=sale_ref,
            payload={"payout_id": payout_id, "error": str(exc)[:300]})
        return {"ok": True, "payout": _get_payout(payout_id)}

    if batch_status != "SUCCESS":
        # The rail accepted the payout but has not completed it. It is
        # NOT confirmed: no balance is credited and the statement shows
        # it as submitted until refresh_payout sees a terminal state
        # (oversight finding, Dec 27).
        with _lock:
            conn = _connect()
            try:
                conn.execute(
                    "UPDATE partner_payouts SET status = 'submitted',"
                    " rail_ref = ?, queue_reason = '', updated_at = ?"
                    " WHERE payout_id = ?",
                    (rail_ref, time.time(), payout_id))
                conn.commit()
            finally:
                conn.close()
        partner_ledger.append_event(
            "payout_submitted", partner_id=partner_id, sale_ref=sale_ref,
            payload={"payout_id": payout_id, "rail": payout["rail"],
                     "amount_cents": payout["amount_cents"],
                     "rail_ref": rail_ref, "batch_status": batch_status})
        return {"ok": True, "payout": _get_payout(payout_id)}

    _mark_payout_confirmed(payout, rail_ref)
    return {"ok": True, "payout": _get_payout(payout_id)}


def _mark_payout_confirmed(payout: Dict[str, Any], rail_ref: str) -> None:
    with _lock:
        conn = _connect()
        try:
            conn.execute(
                "UPDATE partner_payouts SET status = 'confirmed',"
                " rail_ref = ?, queue_reason = '', updated_at = ?"
                " WHERE payout_id = ?",
                (rail_ref, time.time(), payout["payout_id"]))
            conn.commit()
        finally:
            conn.close()
    partner_ledger.append_event(
        "payout_confirmed", partner_id=payout["partner_id"],
        sale_ref=payout["sale_ref"],
        payload={"payout_id": payout["payout_id"], "rail": payout["rail"],
                 "amount_cents": payout["amount_cents"],
                 "rail_ref": rail_ref})
    _maybe_flag_tax_threshold(payout["partner_id"])


def refresh_payout(payout_id: str) -> Dict[str, Any]:
    """Poll the rail for a submitted payout's terminal state.

    PayPal batches are asynchronous: creation is not payment. Only a
    batch in a terminal SUCCESS state confirms the payout; DENIED /
    CANCELED fails it (re-dispatchable); anything else stays submitted.
    """
    payout = _get_payout(payout_id)
    if payout is None:
        return {"ok": False, "error": "unknown payout"}
    if payout["status"] != "submitted":
        return {"ok": True, "payout": payout}
    if payout["rail"] != "paypal" or not payout["rail_ref"]:
        return {"ok": True, "payout": payout}
    try:
        data = _paypal_client().get_payout_batch(payout["rail_ref"])
    except Exception as exc:
        return {"ok": False, "error": f"payout status check failed: {exc}",
                "payout": payout}
    header = (data or {}).get("batch_header") or {}
    status = str(header.get("batch_status") or "").upper()
    if status == "SUCCESS":
        _mark_payout_confirmed(payout, payout["rail_ref"])
    elif status in ("DENIED", "CANCELED"):
        with _lock:
            conn = _connect()
            try:
                conn.execute(
                    "UPDATE partner_payouts SET status = 'failed',"
                    " queue_reason = ?, updated_at = ? WHERE payout_id = ?",
                    (f"paypal_batch_{status.lower()}", time.time(),
                     payout_id))
                conn.commit()
            finally:
                conn.close()
        partner_ledger.append_event(
            "payout_failed", partner_id=payout["partner_id"],
            sale_ref=payout["sale_ref"],
            payload={"payout_id": payout_id,
                     "error": f"paypal_batch_{status.lower()}"})
    return {"ok": True, "payout": _get_payout(payout_id)}


def _dispatch_paypal(partner: Dict[str, Any],
                     payout: Dict[str, Any]) -> Tuple[str, str]:
    """Create a PayPal payout batch; returns (batch_id, batch_status)."""
    client = _paypal_client()
    result = client.create_payout(
        receiver_email=partner["payout_email"],
        amount_cents=payout["amount_cents"],
        sender_item_id=payout["payout_id"],
        note="SINCOR partner share for sale " + payout["sale_ref"],
    )
    batch_id = (result or {}).get("batch_id", "")
    if not batch_id:
        raise RuntimeError("PayPal payout returned no batch id")
    return batch_id, str((result or {}).get("batch_status", "")).upper()


def _dispatch_x402(partner: Dict[str, Any],
                   payout: Dict[str, Any]) -> str:
    executor = _resolve_x402_executor()
    if executor is None:
        raise RuntimeError("x402 executor not configured")
    result = executor(wallet_address=partner["wallet_address"],
                      amount_cents=payout["amount_cents"],
                      sale_ref=payout["sale_ref"],
                      payout_id=payout["payout_id"])
    tx_hash = (result or {}).get("tx_hash", "")
    if not tx_hash:
        raise RuntimeError("x402 executor returned no tx hash")
    return tx_hash


def _paid_this_year_cents(partner_id: str) -> int:
    year_start = time.mktime(time.strptime(
        time.strftime("%Y-01-01", time.localtime()), "%Y-%m-%d"))
    total = 0
    for ev in partner_ledger.list_all_events(partner_id=partner_id):
        if ev["event_type"] == "payout_confirmed" and ev["ts"] >= year_start:
            total += int(ev["payload"].get("amount_cents", 0))
    return total


def _maybe_flag_tax_threshold(partner_id: str) -> None:
    total = _paid_this_year_cents(partner_id)
    if total < TAX_YEAR_THRESHOLD_CENTS:
        return
    already = any(
        ev["event_type"] == "tax_threshold_flagged"
        for ev in partner_ledger.list_all_events(partner_id=partner_id))
    if not already:
        partner_ledger.append_event(
            "tax_threshold_flagged", partner_id=partner_id,
            payload={"paid_year_to_date_cents": total,
                     "threshold_cents": TAX_YEAR_THRESHOLD_CENTS,
                     "note": "2026 1099 threshold reached"})


def record_reversal(*, sale_ref: str, reason: str = "refund") -> Dict[str, Any]:
    """Reverse a sale's split; net the debt against future commissions."""
    splits = [ev for ev in partner_ledger.list_events(sale_ref=sale_ref,
                                                      limit=100)
              if ev["event_type"] == "split_computed"]
    if not splits:
        return {"ok": False, "error": "no split recorded for this sale"}
    split = splits[0]
    partner_id = split["partner_id"]
    share = int(split["payload"].get("partner_share_cents", 0))
    if any(ev["event_type"] == "sale_reversed"
           for ev in partner_ledger.list_events(sale_ref=sale_ref,
                                                limit=100)):
        return {"ok": True, "duplicate": True}
    partner_ledger.append_event(
        "sale_reversed", partner_id=partner_id, sale_ref=sale_ref,
        payload={"reason": reason, "partner_share_cents": share,
                 "gross_cents": split["payload"].get("gross_cents", 0)})
    # An unpaid queued payout for this sale is cancelled by the reversal
    # (marked failed with the reason, never deleted).
    for payout in list_payouts(partner_id=partner_id):
        if payout["sale_ref"] == sale_ref and payout["status"] == "queued":
            with _lock:
                conn = _connect()
                try:
                    conn.execute(
                        "UPDATE partner_payouts SET status = 'failed',"
                        " queue_reason = 'sale_reversed', updated_at = ?"
                        " WHERE payout_id = ?",
                        (time.time(), payout["payout_id"]))
                    conn.commit()
                finally:
                    conn.close()
            partner_ledger.append_event(
                "payout_failed", partner_id=partner_id, sale_ref=sale_ref,
                payload={"payout_id": payout["payout_id"],
                         "error": "sale_reversed"})
    balance = partner_balance_cents(partner_id)
    if balance < 0:
        partner_ledger.append_event(
            "clawback_netted", partner_id=partner_id, sale_ref=sale_ref,
            payload={"amount_cents": 0, "balance_cents": balance,
                     "note": "negative balance nets against future "
                             "commissions before further payouts"})
    return {"ok": True, "partner_id": partner_id,
            "reversed_share_cents": share, "balance_cents": balance}


def run_monthly_payouts() -> Dict[str, Any]:
    """Dispatch queued payouts for monthly-cadence partners (admin run).

    The partner's cadence setting is never mutated: dispatch is told to
    ignore cadence for this run only (oversight finding, Dec 27 — the
    earlier flip-to-instant-and-back could strand a partner on instant
    cadence and left no ledger trace).
    """
    dispatched = []
    for payout in list_payouts(status="queued"):
        partner = get_partner(payout["partner_id"])
        if partner and partner["payout_cadence"] == "monthly" and \
                payout["queue_reason"] in ("monthly_cadence", ""):
            dispatched.append(
                dispatch_payout(payout["payout_id"], ignore_cadence=True))
    return {"ok": True, "dispatched": len(dispatched)}


# --------------------------------------------------------------------------
# Statement + reconciliation (accountability views)
# --------------------------------------------------------------------------

def partner_statement(partner_id: str) -> Optional[Dict[str, Any]]:
    partner = get_partner(partner_id)
    if partner is None:
        return None
    sales: Dict[str, Dict[str, Any]] = {}
    total_share = 0
    for ev in partner_ledger.list_all_events(partner_id=partner_id):
        ref = ev["sale_ref"]
        if not ref:
            continue
        entry = sales.setdefault(ref, {"sale_ref": ref})
        payload = ev["payload"]
        if ev["event_type"] == "sale_attributed":
            entry.update({"rail": payload.get("rail"),
                          "gross_cents": payload.get("gross_cents")})
        elif ev["event_type"] == "split_computed":
            if "partner_share_cents" not in entry:
                total_share += int(payload.get("partner_share_cents", 0))
            entry.update({"partner_share_cents":
                          payload.get("partner_share_cents"),
                          "sincor_share_cents":
                          payload.get("sincor_share_cents")})
        elif ev["event_type"] == "sale_reversed":
            entry["reversed"] = True
    payouts = list_payouts(partner_id=partner_id)
    paid = sum(p["amount_cents"] for p in payouts if p["status"] == "confirmed")
    pending = [{"sale_ref": p["sale_ref"], "rail": p["rail"],
                "amount_cents": p["amount_cents"], "status": p["status"],
                "reason": p["queue_reason"]}
               for p in payouts if p["status"] in ("queued", "failed",
                                                   "dispatching",
                                                   "submitted")]
    return {
        "partner": {k: partner[k] for k in (
            "partner_id", "full_name", "company", "email", "code",
            "status", "payout_cadence", "tax_form_status")},
        "sales": sorted(sales.values(), key=lambda s: s["sale_ref"]),
        "totals": {
            "partner_share_cents": total_share,
            "paid_cents": paid,
            "paid_year_to_date_cents": _paid_this_year_cents(partner_id),
            "balance_cents": partner_balance_cents(partner_id),
        },
        "payouts": payouts,
        "pending": pending,
        "ledger_events": partner_ledger.event_count(),
        "chain_valid": partner_ledger.verify_chain(),
    }


def reconcile() -> Dict[str, Any]:
    """Compare ledger totals against rail records; report every gap."""
    splits: Dict[str, Dict[str, Any]] = {}
    split_counts: Dict[str, int] = {}
    confirmed: Dict[str, int] = {}
    for ev in partner_ledger.list_all_events():
        if ev["event_type"] == "split_computed":
            split_counts[ev["sale_ref"]] = \
                split_counts.get(ev["sale_ref"], 0) + 1
            splits.setdefault(ev["sale_ref"], ev["payload"])
        elif ev["event_type"] == "payout_confirmed":
            confirmed[ev["sale_ref"]] = int(
                ev["payload"].get("amount_cents", 0))
    payouts = {p["sale_ref"]: p for p in list_payouts()}

    paypal_rows: Dict[str, Dict[str, Any]] = {}
    paypal_available = True
    try:
        from sincor2.paypal_checkout import PayPalOrderStore
        store = PayPalOrderStore(data_dir() / "paypal_orders.db")
        conn = sqlite3.connect(str(store.path))
        conn.row_factory = sqlite3.Row
        try:
            cols = [r[1] for r in conn.execute(
                "PRAGMA table_info(paypal_orders)")]
            if "partner_code" in cols:
                for row in conn.execute(
                        "SELECT order_id, partner_code, status"
                        " FROM paypal_orders WHERE partner_code != ''"):
                    paypal_rows[row["order_id"]] = dict(row)
            else:
                paypal_available = False
        finally:
            conn.close()
    except Exception:
        paypal_available = False

    rail_refs: Dict[str, str] = {}
    try:
        from sincor2.rail_routes import _load_events
        for ev in _load_events():
            details = ev.get("details") or {}
            code = details.get("partner_code")
            if code:
                rail_refs[ev.get("challenge_id", "")] = code
    except Exception:
        pass

    discrepancies = []
    for sale_ref, n in split_counts.items():
        if n > 1:
            discrepancies.append({"sale_ref": sale_ref,
                                  "issue": "duplicate_split_events",
                                  "count": n})
    for sale_ref, payload in splits.items():
        payout = payouts.get(sale_ref)
        if payout is None:
            discrepancies.append({"sale_ref": sale_ref,
                                  "issue": "split_without_payout_row"})
            continue
        if payout["status"] == "confirmed":
            if confirmed.get(sale_ref) != payout["amount_cents"]:
                discrepancies.append(
                    {"sale_ref": sale_ref,
                     "issue": "ledger_confirmed_amount_mismatch"})
            if not payout["rail_ref"]:
                discrepancies.append({"sale_ref": sale_ref,
                                      "issue": "confirmed_without_rail_ref"})
    for sale_ref in payouts:
        if sale_ref not in splits:
            discrepancies.append({"sale_ref": sale_ref,
                                  "issue": "payout_without_split"})

    return {
        "ledger_chain_valid": partner_ledger.verify_chain(),
        "splits_recorded": len(splits),
        "split_total_partner_cents": sum(
            int(p.get("partner_share_cents", 0)) for p in splits.values()),
        "payouts_confirmed": sum(1 for p in payouts.values()
                                 if p["status"] == "confirmed"),
        "payouts_queued": sum(1 for p in payouts.values()
                              if p["status"] == "queued"),
        "payouts_failed": sum(1 for p in payouts.values()
                              if p["status"] == "failed"),
        "paypal_rail_records_available": paypal_available,
        "paypal_orders_with_partner_code": len(paypal_rows),
        "rail_events_with_partner_code": len(rail_refs),
        "discrepancies": discrepancies,
    }

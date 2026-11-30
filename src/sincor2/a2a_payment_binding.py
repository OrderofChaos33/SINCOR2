"""Quote-bound, single-use payment binding for the /api/a2a paid skill path.

Closes audit findings 1a/1b (2026-11-29 verification): the legacy
``PaymentVerifier`` check proved only that *someone* sent >= the price in
AXM to the treasury — it never bound the txHash to the caller, the quote,
or the skill, never checked confirmation depth, and never consumed the
hash, so one transfer could pay repeatedly, across skills, for anyone
who learned it.

This module is the binding layer the paid send path now runs BEFORE task
dispatch:

* **Quotes** — ``POST /api/a2a/quote`` issues a ``quote_id`` (payment
  intent) recording skill, amount, caller wallet (when the quote request
  carried a verified identity) and an optional payload digest, with a
  short TTL.
* **Atomic reservation/consumption** — :func:`reserve_payment` runs ONE
  ``BEGIN IMMEDIATE`` transaction on the orders DB that (1) re-validates
  the quote (skill / amount / caller / digest / expiry), (2) claims the
  normalized txHash in the shared ``consumed_onchain_txs`` registry via
  :func:`platform_payments.claim_in_transaction` (claim_system ``"a2a"``,
  claim_ref = quote_id, or an implicit ref derived from
  caller+skill+payload digest when no quote was presented), and
  (3) inserts the payment record keyed by ``(tx_hash, chain_id)``. The
  registry claim and the payment record commit or roll back together —
  there is no window where a hash is consumed without a binding record
  or vice versa.
* **Retry semantics** — the same caller re-presenting the same hash
  under the same quote (or the same implicit ref) gets
  ``already_reserved`` and the caller routes it to the idempotency path
  (cached result / in-flight status / resume). A different caller, a
  different quote, or a different (e.g. higher-priced) skill presenting
  the same hash raises :class:`PaymentBindingError` with kind
  ``"conflict"`` — the send path maps that to HTTP 409.
* **Terminal credit state** — when execution fails after consumption,
  :func:`mark_credit_due` moves the payment record to the terminal
  ``credit_due`` state and writes a durable credit-ledger entry. A
  ``credit_due`` hash can never be re-spent directly on any skill; it is
  redeemable only through the credit ledger. No on-chain refund is
  broadcast from here (fund movement stays founder-gated); recording
  the credit cleanly is the deliverable.

Storage: SQLite in the SAME orders DB as the consumed-tx registry
(:func:`sincor2.data_paths.orders_db_path`), so the registry claim and
the binding record share one file and one transaction.
``SINCOR_A2A_BINDING_DB_PATH`` overrides the path (tests).
"""

from __future__ import annotations

import hashlib
import json
import logging
import os
import sqlite3
import time
import uuid
from typing import Any, Dict, Optional

logger = logging.getLogger(__name__)

ENV_DB_PATH = "SINCOR_A2A_BINDING_DB_PATH"
ENV_QUOTE_TTL_S = "SINCOR_A2A_QUOTE_TTL_S"
DEFAULT_QUOTE_TTL_S = 900

# Payment record states. ``credit_due`` is terminal for spending: the
# hash behind it can never pay for another call directly.
STATE_RESERVED = "reserved"      # claimed, task not yet dispatched
STATE_CONSUMED = "consumed"      # task dispatched against this payment
STATE_SETTLED = "settled"        # task completed; payment final
STATE_CREDIT_DUE = "credit_due"  # execution failed post-consumption

CREDIT_OPEN = "credit_due"
CREDIT_REDEEMED = "redeemed"

CLAIM_SYSTEM = "a2a"


class PaymentBindingError(Exception):
    """Structured payment-binding rejection.

    ``kind`` is one of: ``conflict`` (hash already consumed under a
    different caller/quote/skill — HTTP 409), ``quote_not_found``,
    ``quote_expired``, ``quote_mismatch``, ``credit_due`` (hash is in
    the terminal credit state), ``invalid_tx_hash``, ``store_busy``.
    """

    def __init__(self, kind: str, message: str, **detail: Any) -> None:
        super().__init__(message)
        self.kind = kind
        self.detail = detail


# ---------------------------------------------------------------------------
# Storage
# ---------------------------------------------------------------------------

_DDL = """
CREATE TABLE IF NOT EXISTS a2a_quotes (
    quote_id       TEXT PRIMARY KEY,
    skill_id       TEXT NOT NULL,
    amount_wei     INTEGER NOT NULL,
    caller_wallet  TEXT NOT NULL DEFAULT '',
    chain_id       INTEGER NOT NULL,
    payload_digest TEXT NOT NULL DEFAULT '',
    created_at     REAL NOT NULL,
    expires_at     REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS a2a_payments (
    tx_hash         TEXT NOT NULL,
    chain_id        INTEGER NOT NULL,
    quote_id        TEXT NOT NULL DEFAULT '',
    claim_ref       TEXT NOT NULL,
    caller_wallet   TEXT NOT NULL,
    skill_id        TEXT NOT NULL,
    amount_wei      INTEGER NOT NULL,
    state           TEXT NOT NULL,
    task_id         TEXT NOT NULL DEFAULT '',
    idempotency_key TEXT NOT NULL DEFAULT '',
    created_at      REAL NOT NULL,
    updated_at      REAL NOT NULL,
    PRIMARY KEY (tx_hash, chain_id)
);
CREATE TABLE IF NOT EXISTS a2a_credits (
    id            TEXT PRIMARY KEY,
    tx_hash       TEXT NOT NULL,
    chain_id      INTEGER NOT NULL,
    caller_wallet TEXT NOT NULL,
    skill_id      TEXT NOT NULL,
    amount_wei    INTEGER NOT NULL,
    state         TEXT NOT NULL,
    reason        TEXT NOT NULL DEFAULT '',
    task_id       TEXT NOT NULL DEFAULT '',
    created_at    REAL NOT NULL,
    redeemed_at   REAL
);
CREATE INDEX IF NOT EXISTS idx_a2a_credits_caller
    ON a2a_credits (caller_wallet, state);
"""


def db_path() -> str:
    explicit = os.environ.get(ENV_DB_PATH, "").strip()
    if explicit:
        return explicit
    from sincor2.data_paths import orders_db_path

    return str(orders_db_path())


def _connect() -> sqlite3.Connection:
    path = db_path()
    parent = os.path.dirname(os.path.abspath(path))
    if parent:
        os.makedirs(parent, exist_ok=True)
    conn = sqlite3.connect(path, timeout=30.0)
    conn.row_factory = sqlite3.Row
    conn.executescript(_DDL)
    conn.commit()
    return conn


def _now() -> float:
    return time.time()


def normalize_tx_hash(tx_hash: Any) -> str:
    return str(tx_hash or "").strip().lower()


def payload_digest_for(skill_id: str, caller_wallet: str,
                       input_text: str) -> str:
    """Digest binding a payment to the exact call it pays for."""
    canonical = json.dumps(
        {
            "skill_id": str(skill_id or ""),
            "caller_wallet": str(caller_wallet or "").lower(),
            "input": str(input_text or ""),
        },
        sort_keys=True, separators=(",", ":"), ensure_ascii=True,
    )
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def _quote_ttl_s() -> float:
    try:
        return max(
            60.0,
            float(os.environ.get(ENV_QUOTE_TTL_S, "") or DEFAULT_QUOTE_TTL_S),
        )
    except (TypeError, ValueError):
        return float(DEFAULT_QUOTE_TTL_S)


# ---------------------------------------------------------------------------
# Quotes
# ---------------------------------------------------------------------------

def issue_quote(*, skill_id: str, amount_wei: int, chain_id: int,
                caller_wallet: str = "",
                payload_digest: str = "") -> Dict[str, Any]:
    """Issue a payment intent. Returns the stored quote record."""
    quote_id = "q_" + uuid.uuid4().hex
    now = _now()
    record = {
        "quote_id": quote_id,
        "skill_id": str(skill_id),
        "amount_wei": int(amount_wei),
        "caller_wallet": str(caller_wallet or "").lower(),
        "chain_id": int(chain_id),
        "payload_digest": str(payload_digest or ""),
        "created_at": now,
        "expires_at": now + _quote_ttl_s(),
    }
    with _connect() as conn:
        conn.execute(
            "INSERT INTO a2a_quotes (quote_id, skill_id, amount_wei,"
            " caller_wallet, chain_id, payload_digest, created_at,"
            " expires_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
            (record["quote_id"], record["skill_id"], record["amount_wei"],
             record["caller_wallet"], record["chain_id"],
             record["payload_digest"], record["created_at"],
             record["expires_at"]),
        )
        conn.commit()
    return record


def get_quote(quote_id: str) -> Optional[Dict[str, Any]]:
    if not quote_id:
        return None
    with _connect() as conn:
        row = conn.execute(
            "SELECT * FROM a2a_quotes WHERE quote_id = ?",
            (str(quote_id),),
        ).fetchone()
    return dict(row) if row else None


# ---------------------------------------------------------------------------
# Reservation / consumption
# ---------------------------------------------------------------------------

def _implicit_claim_ref(caller_wallet: str, skill_id: str,
                        digest: str) -> str:
    return f"a2a-send:{caller_wallet.lower()}:{skill_id}:{digest}"


def claim_ref_for(*, quote_id: str, caller_wallet: str, skill_id: str,
                  payload_digest: str) -> str:
    """The claim_ref a send with these parameters would reserve under."""
    if quote_id:
        return str(quote_id)
    return _implicit_claim_ref(caller_wallet, skill_id, payload_digest)


def reserve_payment(*, tx_hash: str, chain_id: int, skill_id: str,
                    caller_wallet: str, amount_wei: int,
                    quote_id: str = "",
                    payload_digest: str = "",
                    idempotency_key: str = "") -> Dict[str, Any]:
    """Atomically consume ``tx_hash`` for exactly one paid call.

    Chain-side validation (sender / recipient / token / amount /
    confirmation depth) is the caller's job and must happen BEFORE this
    call, against the same expectations recorded here. This function
    owns the ledger side: quote re-validation, the shared consumed-tx
    registry claim, and the payment record — in a single transaction.

    Returns ``{"outcome": "reserved" | "already_reserved",
    "payment": {...}}``. Raises :class:`PaymentBindingError` on any
    rejection.
    """
    from sincor2 import platform_payments

    tx = normalize_tx_hash(tx_hash)
    if not tx.startswith("0x") or len(tx) != 66:
        raise PaymentBindingError(
            "invalid_tx_hash", f"malformed tx hash: {tx_hash!r}")
    caller = str(caller_wallet or "").lower()
    now = _now()
    conn = _connect()
    try:
        try:
            conn.execute("BEGIN IMMEDIATE")
        except sqlite3.OperationalError as exc:
            raise PaymentBindingError(
                "store_busy", f"payment store busy: {exc}") from exc
        try:
            claim_ref = ""
            if quote_id:
                row = conn.execute(
                    "SELECT * FROM a2a_quotes WHERE quote_id = ?",
                    (str(quote_id),),
                ).fetchone()
                if row is None:
                    raise PaymentBindingError(
                        "quote_not_found",
                        f"unknown quote_id {quote_id!r}; fetch a fresh "
                        "quote from /api/a2a/quote",
                        quote_id=quote_id)
                quote = dict(row)
                if quote["expires_at"] < now:
                    raise PaymentBindingError(
                        "quote_expired",
                        "quote has expired; fetch a fresh quote and "
                        "re-present the same txHash under it",
                        quote_id=quote_id)
                if quote["skill_id"] != skill_id:
                    raise PaymentBindingError(
                        "quote_mismatch",
                        "quote was issued for skill "
                        f"{quote['skill_id']!r}, not {skill_id!r}",
                        quote_id=quote_id)
                if int(quote["amount_wei"]) != int(amount_wei):
                    raise PaymentBindingError(
                        "quote_mismatch",
                        "quote amount does not match this skill's "
                        "current price",
                        quote_id=quote_id)
                if quote["caller_wallet"] and \
                        quote["caller_wallet"] != caller:
                    raise PaymentBindingError(
                        "quote_mismatch",
                        "quote was issued to a different caller wallet",
                        quote_id=quote_id)
                if quote["payload_digest"] and payload_digest and \
                        quote["payload_digest"] != payload_digest:
                    raise PaymentBindingError(
                        "quote_mismatch",
                        "payload digest does not match the quote",
                        quote_id=quote_id)
                claim_ref = str(quote_id)
            else:
                claim_ref = _implicit_claim_ref(
                    caller, skill_id, payload_digest)

            existing = conn.execute(
                "SELECT * FROM a2a_payments"
                " WHERE tx_hash = ? AND chain_id = ?",
                (tx, int(chain_id)),
            ).fetchone()
            if existing is not None:
                existing = dict(existing)
                if existing["state"] == STATE_CREDIT_DUE:
                    raise PaymentBindingError(
                        "credit_due",
                        "this payment failed after consumption and is "
                        "in a terminal credit_due state; it cannot be "
                        "re-spent directly — redeem it through the "
                        "credit ledger",
                        tx_hash=tx)
                if existing["claim_ref"] == claim_ref and \
                        existing["caller_wallet"] == caller:
                    conn.commit()
                    return {"outcome": "already_reserved",
                            "payment": existing}
                raise PaymentBindingError(
                    "conflict",
                    "txHash already consumed for a different caller, "
                    "quote, or skill",
                    tx_hash=tx)

            claim = platform_payments.claim_in_transaction(
                conn, tx, claim_system=CLAIM_SYSTEM,
                claim_ref=claim_ref, payer_wallet=caller)
            if not claim.get("ok"):
                if claim.get("error") == "tx_hash_already_used":
                    raise PaymentBindingError(
                        "conflict",
                        "txHash already consumed by another "
                        "entitlement ("
                        f"{claim.get('consumed_by_system')}:"
                        f"{claim.get('consumed_by_ref')})",
                        tx_hash=tx)
                raise PaymentBindingError(
                    str(claim.get("error") or "claim_failed"),
                    f"consumed-tx claim failed: {claim.get('error')}",
                    tx_hash=tx)

            record = {
                "tx_hash": tx,
                "chain_id": int(chain_id),
                "quote_id": str(quote_id or ""),
                "claim_ref": claim_ref,
                "caller_wallet": caller,
                "skill_id": str(skill_id),
                "amount_wei": int(amount_wei),
                "state": STATE_RESERVED,
                "task_id": "",
                "idempotency_key": str(idempotency_key or ""),
                "created_at": now,
                "updated_at": now,
            }
            conn.execute(
                "INSERT INTO a2a_payments (tx_hash, chain_id, quote_id,"
                " claim_ref, caller_wallet, skill_id, amount_wei, state,"
                " task_id, idempotency_key, created_at, updated_at)"
                " VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (record["tx_hash"], record["chain_id"],
                 record["quote_id"], record["claim_ref"],
                 record["caller_wallet"], record["skill_id"],
                 record["amount_wei"], record["state"], "",
                 record["idempotency_key"], now, now),
            )
            conn.commit()
            return {"outcome": "reserved", "payment": record}
        except PaymentBindingError:
            conn.rollback()
            raise
        except Exception:
            conn.rollback()
            raise
    finally:
        conn.close()


def get_payment(tx_hash: str, chain_id: int) -> Optional[Dict[str, Any]]:
    tx = normalize_tx_hash(tx_hash)
    with _connect() as conn:
        row = conn.execute(
            "SELECT * FROM a2a_payments WHERE tx_hash = ? AND chain_id = ?",
            (tx, int(chain_id)),
        ).fetchone()
    return dict(row) if row else None


def _transition(tx_hash: str, chain_id: int, state: str,
                task_id: str = "",
                from_states: tuple = ()) -> Optional[Dict[str, Any]]:
    tx = normalize_tx_hash(tx_hash)
    guard = ""
    params: list = [state]
    if task_id:
        set_clause = "state = ?, task_id = ?, updated_at = ?"
        params.append(task_id)
    else:
        set_clause = "state = ?, updated_at = ?"
    params.append(_now())
    params.extend([tx, int(chain_id)])
    if from_states:
        guard = " AND state IN (%s)" % ",".join(
            "?" for _ in from_states)
        params.extend(from_states)
    with _connect() as conn:
        conn.execute(
            f"UPDATE a2a_payments SET {set_clause}"
            f" WHERE tx_hash = ? AND chain_id = ?{guard}",
            params,
        )
        conn.commit()
        row = conn.execute(
            "SELECT * FROM a2a_payments WHERE tx_hash = ? AND chain_id = ?",
            (tx, int(chain_id)),
        ).fetchone()
    return dict(row) if row else None


def attach_task(tx_hash: str, chain_id: int,
                task_id: str) -> Optional[Dict[str, Any]]:
    """Link a created task to its payment (reserved -> consumed).

    The eager execution path can finalize (and settle) a task before
    the send handler attaches it, so attaching must never regress the
    state: reserved advances to consumed, consumed/settled keep their
    state and only gain the task link, credit_due is left untouched.
    """
    tx = normalize_tx_hash(tx_hash)
    conn = _connect()
    try:
        conn.execute("BEGIN IMMEDIATE")
        conn.execute(
            "UPDATE a2a_payments SET task_id = ?, updated_at = ?, "
            "state = CASE WHEN state = ? THEN ? ELSE state END "
            "WHERE tx_hash = ? AND chain_id = ? "
            "AND state IN (?, ?, ?) AND (task_id = '' OR task_id = ?)",
            (task_id, _now(), STATE_RESERVED, STATE_CONSUMED, tx,
             int(chain_id), STATE_RESERVED, STATE_CONSUMED,
             STATE_SETTLED, task_id),
        )
        conn.commit()
    finally:
        conn.close()
    return get_payment(tx, chain_id)


def mark_settled(tx_hash: str, chain_id: int) -> Optional[Dict[str, Any]]:
    return _transition(tx_hash, chain_id, STATE_SETTLED,
                       from_states=(STATE_RESERVED, STATE_CONSUMED))


# ---------------------------------------------------------------------------
# Credit ledger (terminal credit_due state)
# ---------------------------------------------------------------------------

def mark_credit_due(tx_hash: str, chain_id: int, *, reason: str = "",
                    task_id: str = "") -> Optional[Dict[str, Any]]:
    """Move a consumed payment to terminal ``credit_due`` + ledger entry.

    Idempotent: a payment already in ``credit_due`` returns its existing
    credit record. Returns the credit record, or None when the payment
    is unknown (nothing was consumed, so no credit exists).
    """
    tx = normalize_tx_hash(tx_hash)
    now = _now()
    conn = _connect()
    try:
        conn.execute("BEGIN IMMEDIATE")
        try:
            row = conn.execute(
                "SELECT * FROM a2a_payments"
                " WHERE tx_hash = ? AND chain_id = ?",
                (tx, int(chain_id)),
            ).fetchone()
            if row is None:
                conn.commit()
                return None
            payment = dict(row)
            if payment["state"] == STATE_SETTLED:
                # A settled payment is final — no credit can be due.
                conn.commit()
                return None
            existing = conn.execute(
                "SELECT * FROM a2a_credits WHERE tx_hash = ?"
                " AND chain_id = ? AND state = ?",
                (tx, int(chain_id), CREDIT_OPEN),
            ).fetchone()
            if existing is not None:
                conn.commit()
                return dict(existing)
            credit = {
                "id": "cred_" + uuid.uuid4().hex,
                "tx_hash": tx,
                "chain_id": int(chain_id),
                "caller_wallet": payment["caller_wallet"],
                "skill_id": payment["skill_id"],
                "amount_wei": int(payment["amount_wei"]),
                "state": CREDIT_OPEN,
                "reason": str(reason or ""),
                "task_id": str(task_id or payment.get("task_id") or ""),
                "created_at": now,
                "redeemed_at": None,
            }
            conn.execute(
                "INSERT INTO a2a_credits (id, tx_hash, chain_id,"
                " caller_wallet, skill_id, amount_wei, state, reason,"
                " task_id, created_at, redeemed_at)"
                " VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (credit["id"], credit["tx_hash"], credit["chain_id"],
                 credit["caller_wallet"], credit["skill_id"],
                 credit["amount_wei"], credit["state"], credit["reason"],
                 credit["task_id"], credit["created_at"], None),
            )
            conn.execute(
                "UPDATE a2a_payments SET state = ?, updated_at = ?"
                " WHERE tx_hash = ? AND chain_id = ?",
                (STATE_CREDIT_DUE, now, tx, int(chain_id)),
            )
            conn.commit()
            return credit
        except Exception:
            conn.rollback()
            raise
    finally:
        conn.close()


def get_credit_for_tx(tx_hash: str,
                      chain_id: int) -> Optional[Dict[str, Any]]:
    tx = normalize_tx_hash(tx_hash)
    with _connect() as conn:
        row = conn.execute(
            "SELECT * FROM a2a_credits WHERE tx_hash = ? AND chain_id = ?"
            " ORDER BY created_at DESC LIMIT 1",
            (tx, int(chain_id)),
        ).fetchone()
    return dict(row) if row else None


def list_credits(caller_wallet: str,
                 state: str = CREDIT_OPEN) -> list:
    with _connect() as conn:
        rows = conn.execute(
            "SELECT * FROM a2a_credits WHERE caller_wallet = ?"
            " AND state = ? ORDER BY created_at",
            (str(caller_wallet or "").lower(), state),
        ).fetchall()
    return [dict(r) for r in rows]

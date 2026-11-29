"""Settle -> fee bridge: book the platform fee for OFFCHAIN settlements.

The leak (verified 2026-11-07): the A2A marketplace settles on the
internal offchain AXM ledger — no onchain ``Transfer`` ever fires — while
the fee-event listener (``onchain.fee_event_listener``) only watches
onchain AXM transfers into the treasury.  Settlement volume therefore
produced ZERO fee obligations: the settle plane and the fee plane were
disconnected, and the 500 bps platform fee on every settled task simply
evaporated from the books.

This bridge closes the gap at the settlement completion sites in
``a2a_inbound_market`` (``submit_proof`` and the sybil-hold release,
which mirrors its settlement tail).  On each completed settlement it
books the locked 500 bps fee (fee policy 2026-09-26: 5 %, 100 % to
treasury, no burn) as a PENDING obligation in the same
``ConversionLedger`` the listener writes to, via the same
``record_pending_conversion`` entry point.

ACCRUAL ONLY — hard rules:
* Obligations are pending ledger entries.  The conversion executor
  stays DISARMED (``FeeConversionConfig.armed`` is never touched here),
  and this module never signs, never broadcasts, never moves funds.
* Booking NEVER bricks settlement: any failure is logged and swallowed,
  mirroring the stake-release / pool-spend / recoup tail blocks.

Idempotency (the W-227 lesson — ``record_inflow`` once double-booked
when its dedupe key was absent): the obligation id derives
deterministically from the task id and the fee amount via
``pending_conversion_id``.  The dedupe key placed in the source's
``tx_hash`` slot is the task id itself when it fits the 16-char id
window (marketplace task ids do: ``tsk_`` + 10 hex), otherwise a
sha256 prefix of it — and the full task id always rides in
``source["task_id"]`` for reconciliation.  Re-booking the same
settlement (retry, hold-release race, duplicate settle event) resolves
to the same obligation id and is a no-op.
"""

from __future__ import annotations

import hashlib
import logging
import os
from typing import Any, Dict, Optional

from sincor2.onchain.fee_conversion_executor import (
    ConversionLedger,
    pending_conversion_id,
    record_pending_conversion,
)

logger = logging.getLogger("sincor.treasury.settle_fee_bridge")

# Locked fee policy (2026-09-26): 5 % platform fee, 100 % to treasury.
# Mirrors marketplace.settlement.PLATFORM_FEE_BPS and
# a2a_integration.A2A_PLATFORM_FEE_BPS (both 500).
SETTLE_FEE_BPS = 500
_BPS_DENOM = 10_000
_AXM_DECIMALS = 10 ** 18

_ledger_cache: Dict[str, ConversionLedger] = {}


def _default_ledger_path() -> str:
    """The fee ledger path — identical resolution to the listener's, so
    bridge obligations and listener obligations land in ONE store."""
    from sincor2.onchain.fee_event_listener import _default_ledger_path as _p

    return _p()


def _ledger() -> ConversionLedger:
    path = _default_ledger_path()
    ledger = _ledger_cache.get(path)
    if ledger is None:
        ledger = ConversionLedger(path)
        _ledger_cache[path] = ledger
    return ledger


def _dedupe_key(task_id: str) -> str:
    """Deterministic per-settlement key for ``pending_conversion_id``.

    ``pending_conversion_id`` embeds ``source["tx_hash"][:16]`` in the
    obligation id.  Marketplace task ids fit that window whole, so the
    id carries the full task id; longer ids fall back to a stable
    sha256 prefix (the full id still rides in ``source["task_id"]``).
    """
    if len(task_id) <= 16:
        return task_id
    return hashlib.sha256(task_id.encode("utf-8")).hexdigest()[:16]


def settlement_fee_wei(amount_axm: float) -> int:
    """500 bps of a settlement amount, in AXM wei (floor, like the
    marketplace's own ``_compute_platform_fee_wei``)."""
    try:
        amount_wei = int(round(float(amount_axm) * _AXM_DECIMALS))
    except (TypeError, ValueError):
        return 0
    if amount_wei <= 0:
        return 0
    return (amount_wei * SETTLE_FEE_BPS) // _BPS_DENOM


def book_settlement_fee(
    *,
    task_id: str,
    amount_axm: float,
    agent_id: Optional[str] = None,
    poster_id: Optional[str] = None,
    ledger: Optional[ConversionLedger] = None,
) -> Optional[Dict[str, Any]]:
    """Book the 500 bps fee obligation for one completed settlement.

    Returns the obligation dict (new or pre-existing), or None when the
    fee is zero/dust or booking failed.  Idempotent per task id: a
    second call for the same settlement returns the SAME obligation and
    writes nothing new.  Never raises.
    """
    fee_wei = settlement_fee_wei(amount_axm)
    if fee_wei <= 0 or not task_id:
        return None
    source: Dict[str, Any] = {
        # Dedupe slot: pending_conversion_id keys on source["tx_hash"].
        # This is an OFFCHAIN settlement — there is no chain tx; the key
        # is the settlement's own deterministic id (see module docstring).
        "tx_hash": _dedupe_key(str(task_id)),
        "task_id": str(task_id),
        "agent_id": agent_id,
        "poster_id": poster_id,
        "settlement_amount_axm": str(amount_axm),
        "fee_bps": SETTLE_FEE_BPS,
        "bridge": "settle_fee_bridge",
        "origin": "offchain_marketplace_settlement",
    }
    try:
        book = ledger or _ledger()
        oid = pending_conversion_id("AXM", fee_wei, source)
        existing = book.get(oid)
        if existing is not None:
            logger.debug(
                "settle-fee bridge: obligation %s already booked for "
                "task %s; skipped (idempotent)", oid, task_id)
            return existing
        ob = record_pending_conversion(book, "AXM", fee_wei, source)
        logger.info(
            "settle-fee bridge: obligation %s booked (fee %d wei of "
            "%.6f AXM, task=%s)", ob["id"], fee_wei, float(amount_axm),
            task_id)
        return ob
    except Exception as exc:  # booking must never brick settlement
        logger.error(
            "settle-fee bridge: booking failed for task %s: %s",
            task_id, exc)
        return None

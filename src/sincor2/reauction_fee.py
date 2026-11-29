"""P04 — dual-pool re-auction fee: book the re-auction fee for OFFCHAIN
marketplace settlements of re-auctioned tasks.

The rule (SKU unblock report 2026-11-28, section 4.1; catalog basis in
``contracts/escrow/REAUCTION_FEE_RULE.md`` for the onchain half):

  * A task that expires unassigned / claimed-but-unfinished can be
    re-auctioned by its poster (operator ``relist_task`` stamps
    ``relist_count`` on the task). When such a task finally settles, a
    re-auction fee of ``REAUCTION_FEE_BPS`` (1000 = 10% of the settled
    task value) books to treasury.
  * The 10% rate is the researched P04 price and is UNRATIFIED. The
    rule therefore sits behind a DEFAULT-OFF flag
    (``SINCOR_REAUCTION_FEE_ENABLED``): with the flag off, settlements
    book nothing and behavior is byte-for-byte today's. Ratification is
    a configuration flip (plus, if the founder sets a different rate, a
    one-line change to ``REAUCTION_FEE_BPS``) — not a new build.
  * No fee on a first auction: ``relist_count == 0`` books nothing even
    with the flag on.
  * Booking lands as a PENDING obligation in the same
    ``ConversionLedger`` the fee-event listener and the settle->fee
    bridge write to, via the same ``record_pending_conversion`` entry
    point.

ACCRUAL ONLY — hard rules (mirroring settle_fee_bridge):
* Obligations are pending ledger entries. The conversion executor
  stays DISARMED (``FeeConversionConfig.armed`` is never touched here),
  and this module never signs, never broadcasts, never moves funds.
* Booking NEVER bricks settlement: any failure is logged and swallowed.

Idempotency (the W-227 lesson — ``record_inflow`` once double-booked
when its dedupe key was absent): the obligation id derives
deterministically via ``pending_conversion_id`` from a dedupe key that
is a sha256 prefix of ``reauction:<task_id>:<relist_count>`` — stable
per re-auction settlement, and distinct from the settle->fee bridge's
key for the same task (the two fees are separate obligations; the full
task id also rides in ``source["task_id"]`` for reconciliation).
Re-booking the same settlement (retry, hold-release race, duplicate
settle event) resolves to the same obligation id and is a no-op.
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

logger = logging.getLogger("sincor.treasury.reauction_fee")

# Researched P04 price (catalog basis, 2026-11-23): 10% of re-auctioned
# task value. UNRATIFIED — the rule ships default-off (see
# reauction_fee_enabled); ratifying is a flag flip, and changing the
# rate is a one-line change here.
REAUCTION_FEE_BPS = 1000
_BPS_DENOM = 10_000
_AXM_DECIMALS = 10 ** 18

_FLAG_ENV = "SINCOR_REAUCTION_FEE_ENABLED"
_TRUE_VALUES = {"1", "true", "yes", "on"}

_ledger_cache: Dict[str, ConversionLedger] = {}


def reauction_fee_enabled() -> bool:
    """The default-off rule flag. Read at call time so tests and the
    operator can flip it without a restart of the importing process's
    module state."""
    return os.environ.get(_FLAG_ENV, "").strip().lower() in _TRUE_VALUES


def _default_ledger_path() -> str:
    """The fee ledger path — identical resolution to the listener's, so
    re-auction obligations, bridge obligations, and listener obligations
    land in ONE store."""
    from sincor2.onchain.fee_event_listener import _default_ledger_path as _p

    return _p()


def _ledger() -> ConversionLedger:
    path = _default_ledger_path()
    ledger = _ledger_cache.get(path)
    if ledger is None:
        ledger = ConversionLedger(path)
        _ledger_cache[path] = ledger
    return ledger


def _dedupe_key(task_id: str, relist_count: int) -> str:
    """Deterministic per-re-auction-settlement key for
    ``pending_conversion_id`` (which embeds ``source["tx_hash"][:16]``).
    Namespaced by the ``reauction:`` prefix so it can never collide with
    the settle->fee bridge's per-task key."""
    raw = f"reauction:{task_id}:{relist_count}".encode("utf-8")
    return hashlib.sha256(raw).hexdigest()[:16]


def reauction_fee_wei(amount_axm: float) -> int:
    """1000 bps of a settlement amount, in AXM wei (floor, like the
    marketplace's own fee math)."""
    try:
        amount_wei = int(round(float(amount_axm) * _AXM_DECIMALS))
    except (TypeError, ValueError):
        return 0
    if amount_wei <= 0:
        return 0
    return (amount_wei * REAUCTION_FEE_BPS) // _BPS_DENOM


def book_reauction_fee(
    *,
    task_id: str,
    amount_axm: float,
    relist_count: int,
    agent_id: Optional[str] = None,
    poster_id: Optional[str] = None,
    ledger: Optional[ConversionLedger] = None,
) -> Optional[Dict[str, Any]]:
    """Book the re-auction fee obligation for one completed settlement
    of a re-auctioned task.

    Returns the obligation dict (new or pre-existing), or None when the
    rule does not apply (flag off, first auction, zero/dust fee, no task
    id) or booking failed. Idempotent per task id + relist count: a
    second call for the same settlement returns the SAME obligation and
    writes nothing new. Never raises.
    """
    if not reauction_fee_enabled():
        return None
    try:
        relists = int(relist_count or 0)
    except (TypeError, ValueError):
        relists = 0
    if relists < 1 or not task_id:
        return None
    fee_wei = reauction_fee_wei(amount_axm)
    if fee_wei <= 0:
        return None
    source: Dict[str, Any] = {
        # Dedupe slot: pending_conversion_id keys on source["tx_hash"].
        # This is an OFFCHAIN settlement — there is no chain tx; the key
        # is the settlement's own deterministic id (see module docstring).
        "tx_hash": _dedupe_key(str(task_id), relists),
        "task_id": str(task_id),
        "agent_id": agent_id,
        "poster_id": poster_id,
        "settlement_amount_axm": str(amount_axm),
        "fee_bps": REAUCTION_FEE_BPS,
        "relist_count": relists,
        "bridge": "reauction_fee",
        "origin": "offchain_marketplace_reauction_settlement",
    }
    try:
        book = ledger or _ledger()
        oid = pending_conversion_id("AXM", fee_wei, source)
        existing = book.get(oid)
        if existing is not None:
            logger.debug(
                "re-auction fee: obligation %s already booked for "
                "task %s; skipped (idempotent)", oid, task_id)
            return existing
        ob = record_pending_conversion(book, "AXM", fee_wei, source)
        logger.info(
            "re-auction fee: obligation %s booked (fee %d wei of "
            "%.6f AXM, task=%s, relist_count=%d)",
            ob["id"], fee_wei, float(amount_axm), task_id, relists)
        return ob
    except Exception as exc:  # booking must never brick settlement
        logger.error(
            "re-auction fee: booking failed for task %s: %s",
            task_id, exc)
        return None

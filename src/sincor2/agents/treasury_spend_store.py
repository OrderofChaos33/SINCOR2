"""Durable daily spend counter for the treasury execution agent (W-239).

W-239 (confirmed 2026-12-05) found the treasury agent's $150 daily cap
was dead code: ``_daily_spent()`` summed only ``live_spend_success``
audit events — an event name nothing in the repo writes — so armed live
intents counted as $0, and deleting the audit JSONL silently reset the
count. The control-plane spec §3.2 states the rule this module
implements: a cap whose counter is an event name in an append-only prose
log is not a cap; counters live in a durable store with atomic
reservation, following the ``x402_spend.SpentProofStore`` pattern.

Design:

- Backed by :class:`sincor2.locked_store.LockedJsonStore` with
  ``fail_closed=True``: a lock or parse failure raises
  :class:`LockedStoreError`. There is no code path that turns a broken
  store into a $0 reading — callers on the money path must refuse.
- ``reserve()`` does check-and-record inside a single locked mutation:
  the amount counts toward the daily total from the moment the
  reservation is taken, so two cycles (or two processes) cannot both
  pass under the cap with the same headroom.
- A reservation converts to ``settled`` on confirmed spend, or to
  ``unreconciled`` on ambiguous failure — which still counts. It is
  freed only by an explicit ``release()`` for a definite non-spend.
  Unlike the x402 store there is deliberately NO TTL reaping here: an
  armed treasury intent is a commitment to an external adapter, and
  silently expiring it would undercount real exposure (spec §3.2:
  never silently free on ambiguous failure).
- ``record_spend()`` is the real writer for a confirmed spend with no
  prior reservation — the event the old audit-log counter waited for
  and never saw, now a store record instead of a log line.
"""

from __future__ import annotations

import secrets
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional

from sincor2.locked_store import LockedJsonStore, LockedStoreError

__all__ = [
    "DailyCapExceeded",
    "LockedStoreError",
    "TreasurySpendStore",
]

# A record counts toward the daily cap when the money has moved or is
# committed to move (the SpentProofStore counting rule, W-228..W-231).
_COUNTED_STATUSES = ("reserved", "settled", "unreconciled")


class DailyCapExceeded(RuntimeError):
    """A reservation would push today's counted total over the cap."""


def _utc_day() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%d")


def _utc_now() -> str:
    return datetime.now(timezone.utc).isoformat()


class TreasurySpendStore:
    """Per-day spend records with atomic cap reservation."""

    def __init__(self, path: Path | str) -> None:
        self._path = Path(path)
        self._store = LockedJsonStore(
            self._path, default={"records": []}, fail_closed=True
        )

    @property
    def path(self) -> Path:
        return self._path

    # -- reads ------------------------------------------------------------

    @staticmethod
    def _counts(record: Dict[str, Any]) -> bool:
        return record.get("status") in _COUNTED_STATUSES

    def records(self, day: Optional[str] = None) -> List[Dict[str, Any]]:
        state = self._store.read() or {}
        out = list(state.get("records") or [])
        if day is not None:
            out = [r for r in out if r.get("day") == day]
        return out

    def spent_on_usd(self, day: str) -> float:
        """True counted spend for ``day``. Raises on store failure."""
        return round(
            sum(
                float(r.get("amount_usd") or 0)
                for r in self.records(day)
                if self._counts(r)
            ),
            2,
        )

    def spent_today_usd(self) -> float:
        return self.spent_on_usd(_utc_day())

    # -- writes -------------------------------------------------------------

    def reserve(
        self,
        amount_usd: float,
        *,
        daily_cap_usd: float,
        meta: Optional[Dict[str, Any]] = None,
    ) -> Dict[str, Any]:
        """Atomically check the daily cap and record a reservation.

        Raises :class:`DailyCapExceeded` (recording nothing) when
        today's counted total plus ``amount_usd`` would exceed
        ``daily_cap_usd``. The returned record has status ``reserved``
        and counts toward the cap immediately.
        """
        amount = round(float(amount_usd), 2)
        if amount <= 0:
            raise ValueError("reservation amount must be positive")
        entry: Dict[str, Any] = {
            "id": "tsr-" + secrets.token_hex(8),
            "day": _utc_day(),
            "amount_usd": amount,
            "status": "reserved",
            "recorded_at": _utc_now(),
            "meta": dict(meta or {}),
        }

        def _reserve(state: Dict[str, Any]) -> None:
            records = state.setdefault("records", [])
            total = sum(
                float(r.get("amount_usd") or 0)
                for r in records
                if r.get("day") == entry["day"] and self._counts(r)
            )
            if round(total + amount, 2) > round(float(daily_cap_usd), 2):
                raise DailyCapExceeded(
                    f"reservation ${amount:.2f} on top of today's counted "
                    f"${total:.2f} would exceed the daily cap "
                    f"${float(daily_cap_usd):.2f}"
                )
            records.append(entry)

        self._store.mutate(_reserve)
        return entry

    def record_spend(
        self,
        amount_usd: float,
        *,
        meta: Optional[Dict[str, Any]] = None,
    ) -> Dict[str, Any]:
        """Record a confirmed spend directly (status ``settled``)."""
        amount = round(float(amount_usd), 2)
        if amount <= 0:
            raise ValueError("spend amount must be positive")
        entry: Dict[str, Any] = {
            "id": "tss-" + secrets.token_hex(8),
            "day": _utc_day(),
            "amount_usd": amount,
            "status": "settled",
            "recorded_at": _utc_now(),
            "meta": dict(meta or {}),
        }

        def _add(state: Dict[str, Any]) -> None:
            state.setdefault("records", []).append(entry)

        self._store.mutate(_add)
        return entry

    # -- reservation lifecycle ----------------------------------------------

    def _transition(
        self, record_id: str, from_status: str, to_status: str
    ) -> Dict[str, Any]:
        found: Dict[str, Any] = {}

        def _apply(state: Dict[str, Any]) -> None:
            for record in state.get("records") or []:
                if record.get("id") == record_id:
                    if record.get("status") != from_status:
                        raise ValueError(
                            f"record {record_id} is {record.get('status')!r}, "
                            f"cannot become {to_status!r} from it"
                        )
                    record["status"] = to_status
                    record["updated_at"] = _utc_now()
                    found.update(record)
                    return
            raise ValueError(f"unknown spend record {record_id!r}")

        self._store.mutate(_apply)
        return found

    def settle(self, record_id: str) -> Dict[str, Any]:
        """Convert a reservation to a confirmed spend (still counts)."""
        return self._transition(record_id, "reserved", "settled")

    def mark_unreconciled(self, record_id: str) -> Dict[str, Any]:
        """Flag an ambiguous outcome. Still counts toward the cap."""
        return self._transition(record_id, "reserved", "unreconciled")

    def release(self, record_id: str) -> Dict[str, Any]:
        """Free a reservation for a definite non-spend (stops counting).

        Only an explicit caller decision may release; nothing in this
        store releases on a timer or on a missing file.
        """
        return self._transition(record_id, "reserved", "released")

"""SINAX delivery wiring — confirmed payment -> delivery package.

P14 delivery build (SKU unblock report 2026-11-28, section 4.4). The
issuance core (licensing.py) and the terms/delivery process
(LICENSING.md) existed; this module is the wiring between a payment
event for the P14 link SKU and the package the buyer receives:

  * On a CONFIRMED payment, issue the delivery package exactly once
    per payment id: the signed license payload
    (:func:`sincor2.sinax.licensing.issue_license`), the versioned
    library snapshot tag recorded at issuance, and certificate data
    naming the licensee, seat count, term dates, and snapshot tag.
  * The delivery is recorded in the delivery ledger — licensee, seats,
    term, tag, payment reference — backed by the repo's
    LockedJsonStore, so the one-package-per-payment guarantee holds
    across processes and restarts (the W-219 pattern: an in-memory
    ledger would re-issue on every operator session).
  * Unconfirmed events (pending / unpaid / failed / refunded /
    chargeback / anything not in CONFIRMED_STATUSES) issue NOTHING
    and record NOTHING.
  * A confirmed event that is missing data the pack requires (payment
    id, licensee, snapshot tag) raises DeliveryError instead of
    silently skipping: a paid delivery must surface as an operator
    error, never evaporate.

Safety: this module moves no money and grants nothing by itself — it
records and packages license claims on the operator's word that the
payment rail confirmed the event, so the delivery process has
something checkable to hand a buyer. The issuer secret is supplied by
the operator at delivery time; it is never stored here.
"""

from __future__ import annotations

import os
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Dict, Optional, Union

from sincor2.locked_store import LockedJsonStore
from sincor2.sinax.licensing import PRODUCT, TERM_DAYS, issue_license

# Payment-rail statuses that mean "the money is confirmed". Everything
# else — pending, unpaid, failed, refunded, chargeback, created, or a
# status this module has never heard of — issues nothing.
CONFIRMED_STATUSES = frozenset({"paid", "confirmed", "completed", "succeeded"})


class DeliveryError(ValueError):
    """A confirmed payment event cannot be delivered as specified."""


def _default_store_path() -> Path:
    """Delivery-ledger location: SINAX_DELIVERY_LEDGER_PATH, else the
    data dir. Mirrors licensing's seat-registry resolution
    (``SINCOR_DATA_DIR`` first, then :func:`sincor2.data_paths.data_dir`),
    under a ``sinax`` subfolder."""
    explicit = os.environ.get("SINAX_DELIVERY_LEDGER_PATH", "").strip()
    if explicit:
        return Path(explicit)
    data_root = os.environ.get("SINCOR_DATA_DIR", "").strip()
    if data_root:
        base = Path(data_root)
    else:
        try:
            from sincor2.data_paths import data_dir

            base = data_dir()
        except Exception:
            base = Path(__file__).resolve().parents[3] / "data"
    return base / "sinax" / "delivery_ledger.json"


@dataclass(frozen=True)
class DeliveryPackage:
    """What the buyer receives, and what the ledger records."""

    payment_id: str
    license_payload: dict
    certificate: dict
    snapshot_tag: str
    delivered_at: int

    def record(self) -> dict:
        """The ledger record: the pack's Record step (licensee, seats,
        term, tag, payment reference) plus the full package so a
        re-encountered payment returns the original delivery."""
        return {
            "payment_id": self.payment_id,
            "license_id": self.license_payload["license_id"],
            "licensee": self.certificate["licensee"],
            "seats": self.certificate["seats"],
            "issued_at": self.certificate["issued_at"],
            "expires_at": self.certificate["expires_at"],
            "term_days": self.certificate["term_days"],
            "snapshot_tag": self.snapshot_tag,
            "delivered_at": self.delivered_at,
            "license_payload": self.license_payload,
            "certificate": self.certificate,
        }

    @classmethod
    def from_record(cls, record: dict) -> "DeliveryPackage":
        return cls(
            payment_id=record["payment_id"],
            license_payload=record["license_payload"],
            certificate=record["certificate"],
            snapshot_tag=record["snapshot_tag"],
            delivered_at=int(record["delivered_at"]),
        )


class DeliveryLedger:
    """Durable delivery ledger: payment_id -> delivery record.

    LockedJsonStore-backed (flock + reload-under-lock + atomic
    replace), so every process and restart enforces
    one-package-per-payment against the same record set.
    """

    def __init__(self, store_path: Optional[Union[str, Path]] = None) -> None:
        path = Path(store_path) if store_path is not None else _default_store_path()
        self._store = LockedJsonStore(path, default={}, fail_closed=True)

    def records(self) -> Dict[str, dict]:
        return dict(self._store.read() or {})

    def get(self, payment_id: str) -> Optional[dict]:
        return self.records().get(payment_id)

    def record_once(self, package: DeliveryPackage) -> DeliveryPackage:
        """Record the package if this payment was never delivered;
        return the (possibly pre-existing) package either way."""
        outcome: Dict[str, DeliveryPackage] = {}

        def _apply(state: Dict[str, dict]) -> Dict[str, dict]:
            existing = state.get(package.payment_id)
            if existing is not None:
                outcome["package"] = DeliveryPackage.from_record(existing)
                return state  # idempotent: the original delivery stands
            state[package.payment_id] = package.record()
            outcome["package"] = package
            return state

        self._store.mutate(_apply)
        return outcome["package"]


def deliver_on_payment(
    event: dict,
    secret: str,
    *,
    snapshot_tag: str,
    ledger: Optional[DeliveryLedger] = None,
    delivered_at: Optional[int] = None,
) -> Optional[DeliveryPackage]:
    """Issue the SINAX delivery package for a payment event.

    Returns None when the event is not a confirmed payment (nothing is
    issued or recorded). Returns the pre-existing package when this
    payment id was already delivered. Raises DeliveryError when a
    CONFIRMED event lacks the payment id, licensee, or snapshot tag
    the delivery pack requires.
    """
    status = str((event or {}).get("status", "")).strip().lower()
    if status not in CONFIRMED_STATUSES:
        return None

    payment_id = str(event.get("payment_id") or "").strip()
    if not payment_id:
        raise DeliveryError("confirmed payment event has no payment_id")
    if not str(snapshot_tag or "").strip():
        raise DeliveryError(
            "confirmed payment requires the library snapshot tag "
            "(recorded at issuance per the delivery pack)")
    licensee = str(event.get("licensee") or "").strip()
    if not licensee:
        raise DeliveryError("confirmed payment event has no licensee")
    try:
        seats = int(event.get("seats") or 0)
    except (TypeError, ValueError) as exc:
        raise DeliveryError(f"confirmed payment event has bad seats: {exc}") from exc
    if seats <= 0:
        raise DeliveryError("confirmed payment event has no seat count")

    book = ledger if ledger is not None else DeliveryLedger()
    existing = book.get(payment_id)
    if existing is not None:
        return DeliveryPackage.from_record(existing)

    when = int(delivered_at if delivered_at is not None else time.time())
    issued = issue_license(licensee, seats, secret, issued_at=when)
    lic = issued.license
    certificate = {
        "product": PRODUCT,
        "licensee": lic.licensee,
        "seats": lic.seats,
        "issued_at": lic.issued_at,
        "expires_at": lic.expires_at,
        "term_days": TERM_DAYS,
        "snapshot_tag": str(snapshot_tag),
        "license_id": issued.license_id,
    }
    package = DeliveryPackage(
        payment_id=payment_id,
        license_payload=issued.payload(),
        certificate=certificate,
        snapshot_tag=str(snapshot_tag),
        delivered_at=when,
    )
    return book.record_once(package)

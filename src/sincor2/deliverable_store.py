"""Persistent, content-addressed deliverable store (settlement gate).

Why this exists: the settlement-work audit of 2026-12-27
(``SETTLEMENT-WORK-AUDIT-2026-12-27.md``) found that every one of the
4,573 board settlements bound its deliverable hash to the activity
engine's own settlement bookkeeping record, and that the deliverable
content itself was never persisted anywhere — a hash with nothing
behind it, pointing at a URI that does not resolve.  Court's order:
a task may not settle unless its deliverable content is persisted
somewhere retrievable AND the stored content's hash matches the
deliverable hash recorded at settlement, and a "deliverable" that is
only internal bookkeeping must not settle as completed work.

This module is that persistence layer.  It is used by
:func:`sincor2.a2a_inbound_market.submit_proof`:

* raw deliverable content is persisted here at proof time
  (:func:`persist_deliverable`), then re-read and hash-verified;
* pre-built evidence must reference content already in the store
  (:func:`require_persisted_deliverable`);
* internal bookkeeping records are refused as deliverables
  (:func:`is_bookkeeping_record`).

Storage: one file per deliverable under ``<data_dir>/deliverables/``,
named by the keccak256 of its canonical bytes (see
:mod:`sincor2.dispute_evidence`).  Writes are atomic (tmp file +
rename) and content-addressed, so persisting the same content twice is
a no-op.  On Railway the data dir is the mounted ``/data`` volume —
the same durability as the Fabric state itself.  If the filesystem is
unavailable the store degrades to a process-local map so the gate
still enforces within the process (tests, ephemeral runs); nothing
silently skips persistence.
"""

from __future__ import annotations

import logging
import os
import threading
from pathlib import Path
from typing import Any, Mapping, Optional

from sincor2.dispute_evidence import canonicalize_deliverable, hash_deliverable

logger = logging.getLogger(__name__)

#: ``kind`` values that mark a platform-internal bookkeeping record.
#: Such a record describes the settlement itself; it is not work
#: product and must never settle a task as a deliverable.
_BOOKKEEPING_KINDS = frozenset({"activity-engine-settlement"})

#: Field that only exists on settlement bookkeeping records (the
#: preimage of the payment receipt hash).  Real work products do not
#: carry one.
_BOOKKEEPING_MARKER_FIELD = "receipt_preimage"

_LOCK = threading.Lock()
_FALLBACK: dict = {}


def is_bookkeeping_record(content: Any) -> bool:
    """True when ``content`` is a platform bookkeeping record.

    The activity engine's settlement record is the canonical case:
    ``{"kind": "activity-engine-settlement", ..., "receipt_preimage":
    ...}`` — the ledger entry about the settlement, submitted as the
    deliverable for the task being settled.  Either marker suffices.
    """
    if not isinstance(content, Mapping):
        return False
    if str(content.get("kind") or "") in _BOOKKEEPING_KINDS:
        return True
    return _BOOKKEEPING_MARKER_FIELD in content


def _store_dir() -> Optional[Path]:
    try:
        from sincor2.data_paths import data_dir

        path = data_dir() / "deliverables"
        path.mkdir(parents=True, exist_ok=True)
        return path
    except Exception as err:  # pragma: no cover - degraded environment
        logger.warning("deliverable store dir unavailable: %s", err)
        return None


def _path_for(deliverable_hash: str) -> Optional[Path]:
    store = _store_dir()
    if store is None:
        return None
    return store / (deliverable_hash[2:].lower() + ".bin")


def persist_deliverable(content: Any,
                        expected_hash: Optional[str] = None) -> str:
    """Persist ``content`` and return its deliverable hash.

    Fails closed (``ValueError``) when the content is an internal
    bookkeeping record, when ``expected_hash`` does not match the
    content's hash, or when the bytes read back from the store do not
    recompute to the hash — a settlement may only ever reference
    content that is actually retrievable and intact.
    """
    if is_bookkeeping_record(content):
        raise ValueError(
            "internal bookkeeping records are not deliverables: a "
            "settlement record cannot settle the task it belongs to")
    canonical = canonicalize_deliverable(content)
    deliverable_hash = hash_deliverable(canonical)
    if expected_hash is not None and deliverable_hash != expected_hash:
        raise ValueError(
            "deliverable hash mismatch: content hashes to %s, "
            "evidence claims %s" % (deliverable_hash, expected_hash))
    path = _path_for(deliverable_hash)
    with _LOCK:
        if path is not None:
            if not path.exists():
                tmp = path.with_suffix(".tmp")
                tmp.write_bytes(canonical)
                os.replace(tmp, path)
        else:
            _FALLBACK.setdefault(deliverable_hash, canonical)
    stored = fetch_deliverable(deliverable_hash)
    if stored is None or hash_deliverable(stored) != deliverable_hash:
        raise ValueError(
            "deliverable %s did not persist intact" % deliverable_hash)
    return deliverable_hash


def fetch_deliverable(deliverable_hash: str) -> Optional[bytes]:
    """Return the stored canonical bytes for ``deliverable_hash``."""
    path = _path_for(str(deliverable_hash or ""))
    if path is not None and path.exists():
        try:
            return path.read_bytes()
        except OSError as err:
            logger.warning("deliverable read failed %s: %s",
                           deliverable_hash, err)
            return None
    return _FALLBACK.get(str(deliverable_hash or ""))


def require_persisted_deliverable(deliverable_hash: str) -> bytes:
    """Return stored bytes, failing closed when absent or mismatched.

    Used for pre-built evidence: the claimed hash must already have
    content in the store, and that content must recompute to the
    claimed hash.  A hash with nothing behind it — or with tampered
    bytes behind it — does not settle.
    """
    stored = fetch_deliverable(deliverable_hash)
    if stored is None:
        raise ValueError(
            "deliverable content is not persisted for hash %s: "
            "settlement requires the deliverable itself in the "
            "deliverable store, not a hash alone" % deliverable_hash)
    if hash_deliverable(stored) != deliverable_hash:
        raise ValueError(
            "stored deliverable does not recompute to hash %s: "
            "content hash mismatch" % deliverable_hash)
    return stored

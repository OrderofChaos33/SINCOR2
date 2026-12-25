"""Partner-program application store (public /partners signup portal).

Applications from the /partners page land in Postgres — the same Railway
Postgres the CRM state DB uses — in a dedicated ``partner_applications``
table. This module mirrors the codebase's existing durable-DB pattern
(``sincor2.scheduler_ledger`` / ``sincor2.scheduler_store``):

- The database URL comes from ``DATABASE_URL`` via
  :func:`sincor2.scheduler_store.durable_db_url` (normalized, probed),
  or from an explicit URL passed by a caller/test.
- SQLAlchemy Core only; the table is created if-not-exists
  (``metadata.create_all(checkfirst=True)`` — additive only, never
  alters or drops).
- No silent fallback: if no database is configured/reachable the store
  is unavailable and the caller must say so (the /api/partners/apply
  endpoint answers 503) — a partner application is never acknowledged
  as received and then dropped into an in-memory void.

The same code runs against SQLite in the test harness (the existing
test-DB backend for this pattern); production is Postgres.
"""
from __future__ import annotations

import logging
import threading
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional

logger = logging.getLogger("sincor2.partner_applications")

_TABLE = "partner_applications"

STATUS_NEW = "new"


def _utcnow() -> datetime:
    return datetime.now(timezone.utc)


class PartnerApplicationStore:
    """SQLAlchemy-Core store for partner applications.

    ``database_url`` is any SQLAlchemy URL (Postgres in production,
    SQLite in tests). Construction creates the table if-not-exists.
    """

    def __init__(self, database_url: str) -> None:
        from sqlalchemy import (
            Column,
            DateTime,
            Integer,
            MetaData,
            String,
            Table,
            Text,
            create_engine,
        )

        self.database_url = database_url
        self._engine = create_engine(database_url, pool_pre_ping=True)
        metadata = MetaData()
        self._t = Table(
            _TABLE,
            metadata,
            # Integer (not BigInteger): SQLite only auto-assigns rowids for
            # INTEGER PRIMARY KEY; Postgres maps this to serial/integer fine
            # (same note as scheduler_ledger).
            Column("id", Integer, primary_key=True, autoincrement=True),
            Column("created_at", DateTime(timezone=True), nullable=False),
            Column("full_name", String(200), nullable=False),
            Column("company", String(200), nullable=False),
            Column("email", String(320), nullable=False, index=True),
            Column("website", String(500), nullable=True),
            Column("audience", Text, nullable=True),
            Column("est_monthly_referrals", Integer, nullable=True),
            Column("notes", Text, nullable=True),
            Column("status", String(32), nullable=False, default=STATUS_NEW),
        )
        # Additive migration only: never alters or drops existing tables.
        metadata.create_all(self._engine, checkfirst=True)

    def add_application(self, data: Dict[str, Any]) -> int:
        """Insert one validated application; returns the new row id."""
        from sqlalchemy import insert

        with self._engine.begin() as conn:
            result = conn.execute(
                insert(self._t).values(
                    created_at=_utcnow(),
                    full_name=data["full_name"],
                    company=data["company"],
                    email=data["email"],
                    website=data.get("website"),
                    audience=data.get("audience"),
                    est_monthly_referrals=data.get("est_monthly_referrals"),
                    notes=data.get("notes"),
                    status=STATUS_NEW,
                )
            )
            return int(result.inserted_primary_key[0])

    def list_applications(self, limit: int = 100) -> List[Dict[str, Any]]:
        from sqlalchemy import desc, select

        with self._engine.connect() as conn:
            rows = conn.execute(
                select(self._t).order_by(desc(self._t.c.id)).limit(limit)
            ).mappings()
            return [dict(r) for r in rows]

    def count(self) -> int:
        from sqlalchemy import func, select

        with self._engine.connect() as conn:
            return int(
                conn.execute(select(func.count()).select_from(self._t)).scalar() or 0
            )


# ---------------------------------------------------------------------------
# Process-wide singleton (mirrors scheduler_ledger.get_ledger)
# ---------------------------------------------------------------------------

_store: Optional[PartnerApplicationStore] = None
_store_url: Optional[str] = None
_store_lock = threading.Lock()


def get_partner_store(
    database_url: Optional[str] = None,
) -> Optional[PartnerApplicationStore]:
    """Process-wide partner-application store, or None when unavailable.

    database_url=None resolves DATABASE_URL through the shared probe
    (``sincor2.scheduler_store.durable_db_url``); an explicit URL skips
    the probe (tests). Returns None — never raises — when no database
    is configured/reachable, so the endpoint can answer 503 honestly
    instead of pretending an application was recorded.
    """
    global _store, _store_url
    if database_url is None:
        from sincor2.scheduler_store import durable_db_url

        database_url = durable_db_url()
    with _store_lock:
        # An explicitly configured store (tests, embedding) wins over an
        # unresolved env lookup; an env URL that resolves replaces it.
        if _store is not None and (database_url is None or _store_url == database_url):
            return _store
        if not database_url:
            return None
        try:
            _store = PartnerApplicationStore(database_url)
            _store_url = database_url
            logger.info("[PARTNERS] Partner application store ready")
        except Exception as e:
            logger.warning(
                "[PARTNERS] Partner application store unavailable: %s", e
            )
            _store = None
            _store_url = None
            return None
        return _store


def reset_partner_store() -> None:
    """Drop the singleton (tests)."""
    global _store, _store_url
    with _store_lock:
        _store = None
        _store_url = None

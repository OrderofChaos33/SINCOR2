"""Postgres backstop for the A2A marketplace board (2026-12-22).

The board (tasks + bids + commits + proofs) lives in an in-memory
singleton and is persisted to ``/data`` as a JSON file plus a hash-bound
SQLite checkpoint store. On 2026-12-22 production showed every board
save aborting because the latest checkpoint failed its digest check
(``state digest mismatch``) — so /data held only a stale JSON board and
every redeploy lost the board since. This module adds a second,
independent durable copy in the Railway Postgres (``DATABASE_URL``):

* :func:`save_snapshot` — after each successful (or degraded) board
  save, insert the exact canonical JSON text of the board state under a
  monotonic per-(run, name) version, keeping the newest
  ``SINCOR_BOARD_PG_RETAIN`` (default 50) versions.
* :func:`load_latest` — newest snapshot whose stored text still hashes
  to its recorded sha256. Used at boot only when the local sources
  (checkpoint store + JSON file) are missing or empty.

The state text is stored as ``text`` (not ``jsonb``) so the digest is
computed over, and verified against, the exact bytes written — Postgres
jsonb would reorder keys and normalize numbers, reintroducing the
digest-mismatch class of bug this module exists to avoid.

Contract: every public function never raises. A Postgres outage must
never take a board save down; failures are logged and the local
persistence path continues to behave exactly as before.

Gating: enabled when ``DATABASE_URL`` is set, except under the test
harness (FLASK_ENV/ENVIRONMENT=test) where it is opt-in via
``SINCOR_BOARD_PG_ENABLED=1``. ``SINCOR_BOARD_PG_ENABLED=0`` force-
disables it anywhere.
"""

from __future__ import annotations

import hashlib
import json
import logging
import os
import time
from typing import Any, Dict, Optional, Tuple

logger = logging.getLogger("sincor.a2a.board_pg")

BOARD_PG_ENABLED_ENV = "SINCOR_BOARD_PG_ENABLED"
BOARD_PG_RETAIN_ENV = "SINCOR_BOARD_PG_RETAIN"
BOARD_PG_TABLE = "sincor_board_snapshots"

DEFAULT_RUN_ID = "marketplace-board"
DEFAULT_NAME = "board"

_CONNECT_TIMEOUT_S = 10
_MAX_ATTEMPTS = 5


def _truthy(value: Any, default: bool = False) -> bool:
    if value is None or str(value).strip() == "":
        return default
    return str(value).strip().lower() in {"1", "true", "yes", "on"}


def _is_test_env() -> bool:
    env = (os.environ.get("FLASK_ENV")
           or os.environ.get("ENVIRONMENT") or "production").strip().lower()
    return env in {"test", "testing"}


def enabled() -> bool:
    """Whether the Postgres board backstop is active in this process."""
    raw = os.environ.get(BOARD_PG_ENABLED_ENV)
    if raw is not None and str(raw).strip() != "":
        return _truthy(raw) and bool(os.environ.get("DATABASE_URL", "").strip())
    if _is_test_env():
        return False
    return bool(os.environ.get("DATABASE_URL", "").strip())


def _retain() -> int:
    try:
        return max(1, int(os.environ.get(BOARD_PG_RETAIN_ENV, "50")))
    except (TypeError, ValueError):
        return 50


def _db_url() -> str:
    url = os.environ.get("DATABASE_URL", "").strip()
    # SQLAlchemy-style driver suffixes never appear in DATABASE_URL, but
    # strip them defensively; psycopg2 wants plain postgresql://.
    return url.replace("postgresql+psycopg2://", "postgresql://").replace(
        "postgres+psycopg2://", "postgresql://")


def _connect():
    import psycopg2  # imported lazily: psycopg2-binary is a requirement
    return psycopg2.connect(_db_url(), connect_timeout=_CONNECT_TIMEOUT_S)


def _ensure_table(conn) -> None:
    with conn.cursor() as cur:
        cur.execute(
            f"CREATE TABLE IF NOT EXISTS {BOARD_PG_TABLE} ("
            " run_id text NOT NULL,"
            " name text NOT NULL,"
            " version bigint NOT NULL,"
            " state text NOT NULL,"
            " state_sha256 text NOT NULL,"
            " saved_at timestamptz NOT NULL DEFAULT now(),"
            " source text,"
            " PRIMARY KEY (run_id, name, version))")
    conn.commit()


def _digest(state_json: str) -> str:
    return hashlib.sha256(state_json.encode("utf-8")).hexdigest()


def save_snapshot(state: Dict[str, Any], *, run_id: str = DEFAULT_RUN_ID,
                  name: str = DEFAULT_NAME,
                  source: str = "a2a_inbound._save_tasks") -> Optional[int]:
    """Persist ``state`` as the next version for (run_id, name).

    Returns the stored version, or None when disabled/failed. Never
    raises: a Postgres problem must not take the board save down.
    """
    if not enabled():
        return None
    try:
        state_json = json.dumps(state, sort_keys=True)
    except (TypeError, ValueError) as err:
        logger.warning("[A2A-PG] board snapshot not JSON-serializable: %s", err)
        return None
    digest = _digest(state_json)
    conn = None
    last_error: Optional[BaseException] = None
    try:
        conn = _connect()
        _ensure_table(conn)
        for attempt in range(_MAX_ATTEMPTS):
            try:
                with conn.cursor() as cur:
                    cur.execute(
                        f"SELECT COALESCE(MAX(version), 0) FROM {BOARD_PG_TABLE}"
                        " WHERE run_id = %s AND name = %s", (run_id, name))
                    version = int(cur.fetchone()[0]) + 1
                    cur.execute(
                        f"INSERT INTO {BOARD_PG_TABLE} (run_id, name,"
                        " version, state, state_sha256, source)"
                        " VALUES (%s, %s, %s, %s, %s, %s)",
                        (run_id, name, version, state_json, digest, source))
                    cur.execute(
                        f"DELETE FROM {BOARD_PG_TABLE} WHERE run_id = %s"
                        f" AND name = %s AND version < ("
                        f" SELECT version FROM {BOARD_PG_TABLE}"
                        f" WHERE run_id = %s AND name = %s"
                        f" ORDER BY version DESC LIMIT 1 OFFSET %s)",
                        (run_id, name, run_id, name, _retain() - 1))
                conn.commit()
                return version
            except Exception as err:  # noqa: BLE001 - unique-version race retry
                conn.rollback()
                last_error = err
                time.sleep(min(0.05, 0.002 * (attempt + 1)))
        logger.warning("[A2A-PG] board snapshot kept losing write races: %s",
                       last_error)
        return None
    except Exception as err:  # noqa: BLE001 - never fatal by contract
        logger.warning("[A2A-PG] board snapshot save failed: %s", err)
        return None
    finally:
        if conn is not None:
            try:
                conn.close()
            except Exception:
                pass


def load_latest(*, run_id: str = DEFAULT_RUN_ID,
                name: str = DEFAULT_NAME
                ) -> Optional[Tuple[int, Dict[str, Any]]]:
    """Newest digest-verified snapshot ``(version, state)`` or None.

    Never raises. A row whose stored text no longer hashes to its
    recorded digest is skipped (logged loudly) — the same fail-closed
    rule as the SQLite checkpoint store.
    """
    if not enabled():
        return None
    conn = None
    try:
        conn = _connect()
        _ensure_table(conn)
        with conn.cursor() as cur:
            cur.execute(
                f"SELECT version, state, state_sha256 FROM {BOARD_PG_TABLE}"
                " WHERE run_id = %s AND name = %s ORDER BY version DESC"
                " LIMIT 10", (run_id, name))
            for version, state_json, state_sha256 in cur.fetchall():
                if _digest(state_json) != state_sha256:
                    logger.error(
                        "[A2A-PG] board snapshot v%s failed digest check;"
                        " trying an older version", version)
                    continue
                try:
                    state = json.loads(state_json)
                except ValueError as err:
                    logger.error("[A2A-PG] board snapshot v%s unparseable: %s",
                                 version, err)
                    continue
                if isinstance(state, dict):
                    return int(version), state
        return None
    except Exception as err:  # noqa: BLE001 - never fatal by contract
        logger.warning("[A2A-PG] board snapshot load failed: %s", err)
        return None
    finally:
        if conn is not None:
            try:
                conn.close()
            except Exception:
                pass

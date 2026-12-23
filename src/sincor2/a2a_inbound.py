"""Inbound A2A engine. Agents register, heartbeat, bid, prove; AXM-denominated
accounting, with user-initiated transfers verified on Base."""
from __future__ import annotations

import hashlib
import hmac
import json
import logging
import os
import re
import shutil
import threading
import time
from collections import deque
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Dict, List, Optional

try:  # POSIX advisory locks for cross-instance mutual exclusion (W-201)
    import fcntl
except ImportError:  # pragma: no cover - non-POSIX platforms
    fcntl = None  # type: ignore[assignment]

from flask import Flask, jsonify

from sincor2.card_sanitize import (
    AGENT_ID_MAX_LEN,
    DESCRIPTION_MAX_LEN,
    NAME_MAX_LEN,
    SKILL_FIELD_MAX_LEN,
    TAG_MAX_LEN,
    VERSION_MAX_LEN,
    sanitize_card_text,
    sanitize_skills,
    safe_url,
)
from sincor2.contract_net import (
    BASE_CHAIN_ID,
)

logger = logging.getLogger("sincor.a2a.inbound")
HEARTBEAT_TTL_S = 60
AUCTION_WINDOW_MS = 500
MERIT_THRESHOLD_AXM = 5.0
MAX_AGENTS = 10000
MAX_OPEN_TASKS = 200


def max_open_tasks() -> int:
    """Board cap on simultaneously open tasks.

    Env-driven via ``SINCOR_MAX_OPEN_TASKS``; the default is
    ``MAX_OPEN_TASKS`` (200), so with the env var unset or invalid the
    behaviour is exactly the historical hard-coded cap. Values below 1
    fall back to the default: a zero/negative cap would brick the board.
    Read at call time (never cached at import) so an operator can raise
    the cap with a plain env change.
    """
    try:
        value = int(os.environ.get("SINCOR_MAX_OPEN_TASKS", "")
                    or MAX_OPEN_TASKS)
    except (TypeError, ValueError):
        return MAX_OPEN_TASKS
    return value if value >= 1 else MAX_OPEN_TASKS
_AGENT_ID_RE = re.compile(r"^[A-Za-z0-9._:-]{1,128}$")
_WALLET_RE = re.compile(r"^0x[0-9a-fA-F]{40}$")
_FABRIC = None
_FABRIC_LOCK = threading.Lock()
_PLATFORM_AGENT_ID = "sincor-agent-swarm"
_HEARTBEAT_THREAD = None
_HEARTBEAT_STOP = threading.Event()

REPUTATION_MERIT_THRESHOLD = 0.15
"""Reputation at or above this clears probation / requires_merit.

Reputation is earned-only: it is never accepted from a registration
request body. New agents start at 0.0; settlement increments it;
ghosting and upheld quality disputes reduce it. KYA verifies identity,
not competence, so KYA status never feeds this number.
"""


def _apply_reputation(agent: Dict[str, Any], new_value: float) -> float:
    """Set earned reputation and recompute probation / merit / status.

    Single source of truth for the merit threshold so registration,
    settlement, ghosting, and adjudication cannot drift apart.
    Clamps to [0.0, 1.0]. Returns the applied value.
    """
    rep = max(0.0, min(1.0, float(new_value or 0.0)))
    agent["reputation"] = rep
    probation = rep < REPUTATION_MERIT_THRESHOLD
    agent["probation"] = probation
    agent["requires_merit"] = probation
    agent["status"] = "probation" if probation else "live"
    return rep
PROBATION_SEEDS = (
    ("lead-enrichment", 0.8),
    ("lead-enrichment", 1.2),
    ("competitor-intel", 1.5),
    ("outreach-sequence", 1.1),
    ("deal-scoring", 1.8),
    ("content-blog", 2.2),
    ("cashflow-recovery", 2.6),
    ("healthcare-credential-check", 1.4),
    ("toa-decision", 0.9),
    ("lead-enrichment", 4.2),
)


# Sealed-bid seeds (2026-09-26): a dozen tasks across the four target
# verticals, created with the commit/reveal shim.  (skill_id, bounty_axm)
SEALED_PROBATION_SEEDS = (
    # WebBuilder local sites
    ("local-business-site-builder", 2.5),
    ("local-business-site-builder", 3.0),
    ("local-business-site-builder", 1.8),
    # Auto detailing
    ("detailing-booking", 1.2),
    ("detailing-presence", 1.6),
    ("detailing-lead-ingest", 1.0),
    # Lead enrichment / outbound
    ("lead-enrichment", 1.4),
    ("outreach-sequence", 1.1),
    ("deal-scoring", 1.8),
    # Healthcare credentialing / RCM
    ("healthcare-credential-check", 2.2),
    ("dental-billing-scrub", 1.9),
    ("cashflow-recovery", 2.6),
)


def _now_ms() -> int:
    return int(time.time() * 1000)


def _slug(value: str) -> str:
    return (re.sub(r"[^a-z0-9]+", "-", (value or "agent").lower()).strip("-") or "agent")[:80]


_A2A_SECRET_ENV = "SINCOR_A2A_SECRET"


def _a2a_signing_secret() -> str:
    """Resolve the A2A payload-signing secret from the environment.

    FAIL-CLOSED: there is deliberately no hardcoded or demo fallback.
    If the variable is unset or empty, signing raises instead of signing
    with a guessable secret.
    """
    secret = os.environ.get(_A2A_SECRET_ENV, "").strip()
    if not secret:
        raise RuntimeError(
            f"{_A2A_SECRET_ENV} is not set; refusing to sign payloads "
            "with a fallback secret"
        )
    return secret


def sign_payload(payload: Dict[str, Any], secret: Optional[str] = None) -> str:
    """HMAC-SHA256 sign ``payload`` with ``secret``.

    ``secret`` is required: when omitted it is resolved from the
    ``SINCOR_A2A_SECRET`` environment variable, and resolution fails
    closed (``RuntimeError``) if the variable is unset. There is no
    hardcoded demo secret.
    """
    if not secret:
        secret = _a2a_signing_secret()
    body = json.dumps({k: payload[k] for k in sorted(payload) if k != "signature"}, separators=(",", ":"), sort_keys=True)
    return hmac.new(secret.encode(), body.encode(), hashlib.sha256).hexdigest()


class Fabric:
    def __init__(self) -> None:
        self.lock = threading.Lock()
        self.agents: Dict[str, Dict[str, Any]] = {}
        self.tasks: Dict[str, Dict[str, Any]] = {}
        self.bids: Dict[str, Dict[str, Any]] = {}
        self.proofs: Dict[str, Dict[str, Any]] = {}
        # Sealed-bid shim: (task_id, agent_id) -> commitment record. Keyed
        # with a NUL separator; see a2a_inbound_market.commit_bid.
        self.commits: Dict[str, Dict[str, Any]] = {}
        self.events: deque = deque(maxlen=500)
        self.event_seq = 0
        # W-201: keys this instance knows are persisted on disk (set at
        # load time and after every successful save). _save_agents /
        # _save_tasks diff them against the live dicts to tell "deleted
        # by this instance" (honor the deletion) apart from "never seen
        # by this stale instance" (a peer's record — preserve it when
        # merging the fresh on-disk state under the file lock).
        self._persisted_agent_ids: set = set()
        self._persisted_board_ids: Dict[str, set] = {
            "tasks": set(), "bids": set(), "commits": set(), "proofs": set(),
        }

    def publish(self, event_type: str, tags: List[str], payload: Dict[str, Any]) -> Dict[str, Any]:
        event = {"topic": "tasks:broadcast", "type": event_type, "ts": _now_ms(), "tags": list(tags), "payload": payload, "seq": 0}
        with self.lock:
            self.event_seq += 1
            event["seq"] = self.event_seq
            self.events.append(event)
        return event


def get_fabric() -> Fabric:
    global _FABRIC
    if _FABRIC is None:
        with _FABRIC_LOCK:
            if _FABRIC is None:
                _FABRIC = Fabric()
                agents_path = _persist_path()
                agents_file_existed = bool(agents_path is not None and agents_path.is_file())
                restored, expected = _load_agents(_FABRIC)
                _load_tasks(_FABRIC)
                _FABRIC.registry_boot = _registry_persistence_check(restored)
                restore_check = _registry_restore_integrity_check(restored, expected, agents_file_existed)
                _FABRIC.registry_boot["restore_integrity"] = restore_check
                if not _is_test_env():
                    if bool(os.environ.get("RAILWAY_ENVIRONMENT")) and not _FABRIC.registry_boot["persistent"]:
                        logger.error(
                            "[A2A] REGISTRY NOT PERSISTENT: %s — agent registry will NOT survive restarts; mount the /data volume",
                            _FABRIC.registry_boot["reason"],
                        )
                    alarm = restore_check["alarm"]
                    if alarm == "empty":
                        logger.error(
                            "[A2A] REGISTRY RESTORE EMPTY: %s existed but 0 agents were restored — the registry may have been wiped",
                            agents_path,
                        )
                    elif alarm == "short":
                        logger.error(
                            "[A2A] REGISTRY RESTORE SHORT: %s held %d agents at last save but only %d restored (%d missing) — "
                            "the registry may have been partially wiped; investigate before trusting it",
                            agents_path,
                            restore_check["expected"],
                            restored,
                            restore_check["missing"],
                        )
                    elif alarm == "collapse":
                        logger.critical(
                            "[A2A] REGISTRY RESTORE COLLAPSE: %s held %d agents at last save but only %d restored (%d missing) — "
                            "over half the registry is gone; treat the registry as compromised until reviewed",
                            agents_path,
                            restore_check["expected"],
                            restored,
                            restore_check["missing"],
                        )
    return _FABRIC


def reset_fabric() -> Fabric:
    global _FABRIC
    with _FABRIC_LOCK:
        _FABRIC = Fabric()
    return _FABRIC


def _persist_path():
    try:
        from sincor2.data_paths import data_dir
        return data_dir() / "a2a_inbound_agents.json"
    except Exception:
        return None


def _is_test_env() -> bool:
    """True when running under a test harness (never log boot alarms there)."""
    env = (os.environ.get("FLASK_ENV") or os.environ.get("ENVIRONMENT") or "production").strip().lower()
    return env in {"test", "testing"}


def _registry_restore_integrity_check(restored: int, expected: "int | None", file_existed: bool) -> Dict[str, Any]:
    """Boot-time integrity check against a partial registry wipe (W-95).

    The old check only alarmed when the restore was totally empty
    (``restored == 0``); a wipe down to a single attacker-controlled record
    restored silently. This compares the restored count against the
    ``expected_agent_count`` persisted by :func:`_save_agents`.

    Returns ``{"expected": int|None, "restored": int, "missing": int,
    "alarm": None|"empty"|"short"|"collapse"}``. ``alarm`` is ``None`` on a
    clean restore, on first boot (no file), and on files that carry no
    expected count (can't compare — don't alarm on evidence we don't have).

    Tolerance: a drop of up to ``max(1, expected // 10)`` agents is quiet
    (covers legitimate churn between the last save and boot). Beyond that
    the alarm is ``"short"``; losing more than half the registry is a
    ``"collapse"`` (logged at CRITICAL and surfaced via health_snapshot).
    Never raises.
    """
    try:
        if not file_existed:
            return {"expected": expected, "restored": restored, "missing": 0, "alarm": None}
        if restored == 0:
            # Preserves the pre-W-95 total-wipe behavior: any existing file
            # that yields zero agents is loud, even with no expected count.
            return {"expected": expected, "restored": 0, "missing": expected or 0, "alarm": "empty"}
        if expected is None or restored >= expected:
            return {"expected": expected, "restored": restored, "missing": 0, "alarm": None}
        missing = expected - restored
        tolerance = max(1, expected // 10)
        if missing <= tolerance:
            return {"expected": expected, "restored": restored, "missing": missing, "alarm": None}
        alarm = "collapse" if restored * 2 < expected else "short"
        return {"expected": expected, "restored": restored, "missing": missing, "alarm": alarm}
    except Exception as err:  # never fatal at boot
        return {"expected": expected, "restored": restored, "missing": 0, "alarm": None, "error": str(err)}


def _registry_persistence_check(restored_count: int) -> Dict[str, Any]:
    """Boot-time check: is the agent registry on persistent storage?

    Returns ``{"persistent": bool, "data_dir": str, "restored_agents": int,
    "reason": str}``. Off Railway, local/ephemeral storage is expected and
    counts as persistent. On Railway, the data dir must be a mounted volume
    (``/data``), otherwise the registry is wiped on every redeploy/restart.
    Never raises: a failed check reports ``persistent=False`` with the reason.
    """
    try:
        on_railway = bool(os.environ.get("RAILWAY_ENVIRONMENT"))
        from sincor2.data_paths import data_dir
        ddir = str(data_dir())
        if not on_railway:
            return {
                "persistent": True,
                "data_dir": ddir,
                "restored_agents": restored_count,
                "reason": "not on Railway; local storage is expected",
            }
        if os.path.ismount(ddir):
            return {
                "persistent": True,
                "data_dir": ddir,
                "restored_agents": restored_count,
                "reason": "data dir is a mounted volume",
            }
        return {
            "persistent": False,
            "data_dir": ddir,
            "restored_agents": restored_count,
            "reason": "on Railway but data dir is not a mounted volume",
        }
    except Exception as err:  # never fatal at boot
        return {
            "persistent": False,
            "data_dir": "",
            "restored_agents": restored_count,
            "reason": "persistence check failed: %s" % (err,),
        }


@contextmanager
def _store_lock(path: Path):
    """Exclusive cross-process flock on the sidecar ``<path>.lock``
    file (W-201), mirroring FileSealRegistry in hierarchical_cnp and
    the W-212/W-213 stores: graceful degradation to in-process-only
    exclusion when fcntl is unavailable. The lock file is never
    replaced, so the flock stays bound to one inode."""
    path.parent.mkdir(parents=True, exist_ok=True)
    lock_fh = open(Path(str(path) + ".lock"), "a+b")
    try:
        if fcntl is not None:
            fcntl.flock(lock_fh.fileno(), fcntl.LOCK_EX)
        yield
    finally:
        try:
            if fcntl is not None:
                fcntl.flock(lock_fh.fileno(), fcntl.LOCK_UN)
        finally:
            lock_fh.close()


def _atomic_write_text(path: Path, payload: str) -> None:
    """Durably replace ``path`` with ``payload`` (W-201): pid-unique
    tmp file + fsync + ``os.replace`` + directory fsync — the
    FileSealRegistry idiom. A concurrent reader sees the old file or
    the new one, never a torn write."""
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f"{path.name}.tmp-{os.getpid()}")
    with open(tmp, "w", encoding="utf-8") as fh:
        fh.write(payload)
        fh.flush()
        os.fsync(fh.fileno())
    os.replace(tmp, path)
    dir_fd = os.open(str(path.parent), os.O_RDONLY)
    try:
        os.fsync(dir_fd)
    finally:
        os.close(dir_fd)


def _note_persisted_agent_ids(fabric: Fabric) -> None:
    try:
        fabric._persisted_agent_ids = set(fabric.agents)
    except Exception:
        pass


def _note_persisted_board_ids(fabric: Fabric) -> None:
    try:
        fabric._persisted_board_ids = {
            "tasks": set(fabric.tasks), "bids": set(fabric.bids),
            "commits": set(fabric.commits), "proofs": set(fabric.proofs),
        }
    except Exception:
        pass


def _load_agents(fabric: Fabric) -> "tuple":
    """Restore agent records; returns ``(restored, expected)``.

    ``expected`` is the agent count the registry file claims it holds
    (``expected_agent_count``, written by :func:`_save_agents`); ``None``
    when the file carries no count (first-boot / pre-W-95-format files) —
    no integrity comparison is possible in that case.
    """
    path = _persist_path()
    if path is None or not path.is_file():
        _note_persisted_agent_ids(fabric)
        return 0, None
    restored = 0
    expected = None
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
        if isinstance(raw, dict):
            count = raw.get("expected_agent_count")
            if isinstance(count, int) and count >= 0:
                expected = count
        agents = raw.get("agents") if isinstance(raw, dict) else raw
        if isinstance(agents, list):
            for agent in agents:
                if isinstance(agent, dict) and agent.get("agent_id"):
                    fabric.agents[agent["agent_id"]] = agent
                    restored += 1
    except Exception as err:
        logger.warning("[A2A] restore failed: %s", err)
    _note_persisted_agent_ids(fabric)
    return restored, expected


def _save_agents(fabric: Fabric) -> None:
    """Persist the agent registry (W-201 locked reload-merge-save).

    The pre-W-201 save rewrote the whole file from this instance's
    in-memory snapshot with a plain ``path.write_text`` — no lock, no
    reload, non-atomic — so a stale instance silently dropped peer
    registrations and a concurrent reader could observe a torn file.

    Now: flock the sidecar lock, reload the fresh on-disk registry,
    merge (peer's records survive; this instance's records win on key
    conflict; records this instance deleted since its last load/save
    stay deleted), then write atomically (pid-unique tmp + fsync +
    os.replace + dir fsync). Peer records are also folded back into
    the live working set so the singleton converges instead of
    re-saving a stale view. Never raises: a failed write is logged,
    never fatal (the historical contract).
    """
    path = _persist_path()
    if path is None:
        return
    try:
        with _store_lock(path):
            fresh = Fabric()
            _load_agents(fresh)
            known = getattr(fabric, "_persisted_agent_ids", None) or set()
            deleted = set(known) - set(fabric.agents)
            merged = {aid: rec for aid, rec in fresh.agents.items()
                      if aid not in deleted}
            merged.update(fabric.agents)
            for aid, rec in merged.items():
                fabric.agents.setdefault(aid, rec)
            # W-95: persist the expected agent count alongside the registry so a
            # partial wipe (file still parses, records silently dropped) trips the
            # boot-time integrity check in get_fabric().
            written = [a for a in merged.values() if isinstance(a, dict) and a.get("agent_id")]
            _atomic_write_text(
                path,
                json.dumps(
                    {
                        "agents": list(merged.values()),
                        "saved_at": _now_ms(),
                        "expected_agent_count": len(written),
                    }
                ),
            )
            fabric._persisted_agent_ids = set(merged)
    except Exception as err:
        logger.warning("[A2A] persist failed: %s", err)


def _tasks_persist_path():
    """File backing the task listings. ``SINCOR_A2A_TASKS_PATH`` overrides
    for tests; otherwise the persistent data dir (``SINCOR_DATA_DIR``)."""
    override = os.environ.get("SINCOR_A2A_TASKS_PATH", "").strip()
    if override:
        return Path(override)
    try:
        from sincor2.data_paths import data_dir
        return data_dir() / "a2a_inbound_tasks.json"
    except Exception:
        return None


def _tasks_persist_enabled() -> bool:
    """Write-through task persistence.

    On in production, and whenever ``SINCOR_A2A_TASKS_PATH`` explicitly
    opts in. Off by default under FLASK_ENV/ENVIRONMENT=test so existing
    suites keep full in-memory isolation (mirrors the platform_bootstrap
    temp-registry convention); persistence tests set the override.
    """
    if os.environ.get("SINCOR_A2A_TASKS_PATH", "").strip():
        return True
    env = (os.environ.get("FLASK_ENV") or os.environ.get("ENVIRONMENT") or "production").strip().lower()
    return env not in {"test", "testing"}


def _board_checkpoint_db_path():
    """Workflow checkpoint DB for the board: SINCOR_MARKETPLACE_
    CHECKPOINT_PATH, else beside the tasks JSON file."""
    from sincor2.workflow_state import marketplace_checkpoint_path
    return Path(marketplace_checkpoint_path(_tasks_persist_path()))


def _mirror_board_to_checkpoint(state: Dict[str, Any]) -> Optional[int]:
    """Mirror a board snapshot into the workflow checkpoint store
    (hash-bound). Returns the new checkpoint's monotonic version, or
    None when the mirror failed. Best-effort, mirroring _save_tasks'
    contract: the JSON file stays a valid boot source, so a mirror
    failure is logged, never fatal — but the caller records the
    version in the JSON it writes, so boot can tell a paired
    JSON+checkpoint from an unpaired one without trusting clocks."""
    try:
        from sincor2.workflow_state import (
            BOARD_CHECKPOINT_NAME,
            BOARD_RUN_ID,
            WorkflowStateStore,
            save_state_snapshot,
        )
        store = WorkflowStateStore.open(str(_board_checkpoint_db_path()))
        try:
            checkpoint = save_state_snapshot(store, BOARD_RUN_ID,
                                             BOARD_CHECKPOINT_NAME, state)
            return checkpoint.version
        finally:
            store.close()
    except Exception as err:
        logger.warning("[A2A] board checkpoint mirror failed: %s", err)
        return None


def _load_board_checkpoint() -> Optional[Any]:
    """Latest verified board checkpoint from the checkpoint store, or
    None when no snapshot exists. Raises RuntimeError when a checkpoint
    DB exists but is corrupt or fails verification — boot must fail
    closed rather than start with an empty board over checkpointed
    state.

    2026-12-22: a failed verification now first attempts an in-place
    repair (backup + quarantine + salvage of the newest still-verified
    version + fresh store; see _repair_board_checkpoint_store). Only
    when repair cannot recover a verified source does the original
    fail-closed error propagate. Production incident this fixes: the
    latest board checkpoint failed its "state digest mismatch" binding
    check, and because the save path reloads through here before every
    save, EVERY board save was aborted — the board was never persisted.
    """
    db_path = _board_checkpoint_db_path()
    if not db_path.is_file():
        return None
    try:
        return _read_board_checkpoint(db_path)
    except Exception as err:
        original = RuntimeError(
            f"[A2A] board checkpoint store {db_path} is corrupt or "
            f"failed verification: {err}")
        if not _board_autorepair_enabled():
            raise original from err
        logger.error("[A2A] board checkpoint failed verification; "
                     "attempting repair: %s", err)
        repaired = _repair_board_checkpoint_store(str(err))
        if not repaired:
            raise original from err
        # The fresh store may legitimately hold no snapshot (rebuilt
        # from the legacy JSON board only) — that is a clean state.
        return _read_board_checkpoint(db_path)


def _read_board_checkpoint(db_path: Path) -> Optional[Any]:
    if not db_path.is_file():
        return None
    try:
        from sincor2.workflow_state import (
            BOARD_CHECKPOINT_NAME,
            BOARD_RUN_ID,
            WorkflowStateStore,
            load_state_snapshot_checkpoint,
        )
        store = WorkflowStateStore.open(str(db_path))
        try:
            return load_state_snapshot_checkpoint(store, BOARD_RUN_ID,
                                                  BOARD_CHECKPOINT_NAME)
        finally:
            store.close()
    except Exception as err:
        raise RuntimeError(
            f"[A2A] board checkpoint store {db_path} is corrupt or "
            f"failed verification: {err}") from err


BOARD_AUTOREPAIR_ENV = "SINCOR_BOARD_CHECKPOINT_AUTOREPAIR"


def _board_autorepair_enabled() -> bool:
    """Autorepair of a failing board checkpoint store. Default ON in
    production, OFF under the test harness (tests opt in explicitly)."""
    raw = os.environ.get(BOARD_AUTOREPAIR_ENV)
    if raw is None or str(raw).strip() == "":
        return not _is_test_env()
    return str(raw).strip().lower() in {"1", "true", "yes", "on"}


_REPAIR_STATE: Dict[str, bool] = {"attempted": False}
_REPAIR_THREAD_LOCK = threading.Lock()
#: Salvage is skipped on stores this large (event rows): walking the
#: chain row-by-row would hold boot too long; the legacy JSON board is
#: the fallback in that case.
_SALVAGE_MAX_EVENTS = 300_000
_SALVAGE_DEADLINE_S = 25.0


@contextmanager
def _store_lock_nonblocking(path: Path):
    """Try to take the store's sidecar flock WITHOUT waiting. Yields
    True when the lock was taken, False when another thread/process
    holds it. Always releases what it took."""
    path.parent.mkdir(parents=True, exist_ok=True)
    lock_fh = open(Path(str(path) + ".lock"), "a+b")
    took = False
    try:
        if fcntl is None:
            took = True
        else:
            try:
                fcntl.flock(lock_fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
                took = True
            except OSError:
                took = False
        yield took
    finally:
        try:
            if took and fcntl is not None:
                fcntl.flock(lock_fh.fileno(), fcntl.LOCK_UN)
        finally:
            lock_fh.close()


def _repair_board_checkpoint_store(reason: str) -> bool:
    """Repair a board checkpoint store that failed verification.

    2026-12-23 revision after the first production attempt hung the
    worker: the original copied the whole checkpoint DB (multi-GB) as
    a "backup" while holding the store lock — the healthcheck failed
    and the container was killed. Now:

    * runs at most ONCE per process and never waits on the store lock
      (a busy lock means another repair is in flight: give up);
    * never copies the DB — quarantine RENAMES it (and its -wal/-shm)
      to ``<name>.corrupt-<UTC stamp>``, which preserves it byte for
      byte without the copy; only the small JSON side files are copied
      (64 MB cap each) into ``board_backups/<stamp>/``;
    * salvages the newest checkpoint that still verifies against the
      run's hash chain, bounded to _SALVAGE_MAX_EVENTS rows and
      _SALVAGE_DEADLINE_S seconds;
    * rebuilds a fresh store: salvaged snapshot re-checkpointed as v1
      (tasks JSON re-paired), or from the legacy tasks JSON; refuses
      and restores the quarantined store when neither exists so boot
      keeps failing closed.

    Returns True when the board can now load. Never raises.
    """
    if not _REPAIR_THREAD_LOCK.acquire(timeout=0.5):
        logger.warning("[A2A] board checkpoint repair already in progress; "
                       "skipping")
        return False
    try:
        if _REPAIR_STATE["attempted"]:
            logger.warning("[A2A] board checkpoint repair already attempted "
                           "in this process; refusing to retry")
            return False
        _REPAIR_STATE["attempted"] = True
        return _repair_board_checkpoint_store_locked(reason)
    except Exception as err:  # noqa: BLE001 - repair never raises
        logger.error("[A2A] board checkpoint repair failed: %s", err)
        return False
    finally:
        _REPAIR_THREAD_LOCK.release()


def _count_events_ro(db_path: Path, run_id: str) -> Optional[int]:
    """Row count for run_id, via a read-only connection (None when the
    file is not a readable SQLite DB)."""
    import sqlite3
    try:
        conn = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True, timeout=5)
        try:
            row = conn.execute(
                "SELECT COUNT(*) FROM ws_events WHERE run_id = ?",
                (run_id,)).fetchone()
            return int(row[0]) if row else 0
        finally:
            conn.close()
    except Exception:  # noqa: BLE001
        return None


def _repair_board_checkpoint_store_locked(reason: str) -> bool:
    try:
        db_path = Path(_board_checkpoint_db_path())
        if not db_path.is_file():
            return False
        stamp = time.strftime("%Y%m%dT%H%M%SZ", time.gmtime())
        tasks_path = _tasks_persist_path()
        agents_path = _persist_path()
        with _store_lock_nonblocking(db_path) as took:
            if not took:
                logger.warning("[A2A] board checkpoint store is locked by "
                               "another repair; skipping")
                return False
            backup_dir = db_path.parent / "board_backups" / stamp
            backup_dir.mkdir(parents=True, exist_ok=True)
            for src in (tasks_path, agents_path):
                try:
                    if (src is not None and Path(src).is_file()
                            and Path(src).stat().st_size <= 64 * 1024 * 1024):
                        shutil.copy2(src, backup_dir / Path(src).name)
                except Exception as err:  # noqa: BLE001 - best effort copy
                    logger.warning("[A2A] board backup copy failed for %s: %s",
                                   src, err)
            salvaged = None
            deadline = time.monotonic() + _SALVAGE_DEADLINE_S
            try:
                from sincor2.workflow_state import (
                    BOARD_CHECKPOINT_NAME,
                    BOARD_RUN_ID,
                    WorkflowStateStore,
                    salvage_latest_verified_checkpoint,
                )
                probe = WorkflowStateStore.open(str(db_path))
                try:
                    event_count = _count_events_ro(db_path, BOARD_RUN_ID)
                    if event_count is None or event_count <= _SALVAGE_MAX_EVENTS:
                        salvaged = salvage_latest_verified_checkpoint(
                            probe, BOARD_RUN_ID, BOARD_CHECKPOINT_NAME)
                    else:
                        logger.warning(
                            "[A2A] board checkpoint has %d events (> %d); "
                            "skipping salvage", event_count,
                            _SALVAGE_MAX_EVENTS)
                finally:
                    probe.close()
            except Exception as err:  # noqa: BLE001 - unreadable store
                logger.warning("[A2A] board checkpoint salvage probe failed: %s",
                               err)
                salvaged = None
            if time.monotonic() > deadline:
                logger.warning("[A2A] board checkpoint salvage exceeded %.0fs; "
                               "ignoring result", _SALVAGE_DEADLINE_S)
                salvaged = None
            json_state = _read_legacy_tasks_json(tasks_path)
            quarantined = []
            for suffix in ("", "-wal", "-shm"):
                src = Path(str(db_path) + suffix)
                if src.is_file():
                    dst = src.with_name(src.name + f".corrupt-{stamp}")
                    try:
                        os.replace(src, dst)
                        quarantined.append(str(dst))
                    except Exception as err:  # noqa: BLE001
                        logger.warning("[A2A] board checkpoint quarantine "
                                       "failed for %s: %s", src, err)
            if salvaged is None and json_state is None:
                # Nothing verified to rebuild from: put the store back
                # so the caller keeps failing closed on the real file.
                for q in quarantined:
                    original = q.split(".corrupt-")[0]
                    try:
                        os.replace(q, original)
                    except Exception:
                        pass
                logger.error(
                    "[A2A] board checkpoint repair REFUSED (no verified "
                    "checkpoint and no legacy JSON board): %s", reason)
                return False
            if salvaged is not None:
                from sincor2.workflow_state import (
                    BOARD_CHECKPOINT_NAME,
                    BOARD_RUN_ID,
                    WorkflowStateStore,
                    save_state_snapshot,
                )
                fresh = WorkflowStateStore.open(str(db_path))
                try:
                    save_state_snapshot(fresh, BOARD_RUN_ID,
                                        BOARD_CHECKPOINT_NAME, salvaged.state)
                finally:
                    fresh.close()
                _pair_legacy_json_with_checkpoint(tasks_path, salvaged.state, 1)
                logger.warning(
                    "[A2A] board checkpoint store REPAIRED: salvaged verified "
                    "v%d (%d tasks) into a fresh store; failing store "
                    "quarantined as %s; backup at %s; reason: %s",
                    salvaged.version, len(salvaged.state.get("tasks") or []),
                    ", ".join(quarantined) or "(unreadable)", backup_dir, reason)
            else:
                from sincor2.workflow_state import WorkflowStateStore
                fresh = WorkflowStateStore.open(str(db_path))
                fresh.close()
                logger.warning(
                    "[A2A] board checkpoint store REPAIRED: no verified "
                    "checkpoint to salvage; fresh store created, boot "
                    "restores from the legacy JSON board; failing store "
                    "quarantined as %s; backup at %s; reason: %s",
                    ", ".join(quarantined) or "(unreadable)", backup_dir, reason)
            return True
    except Exception as err:  # noqa: BLE001 - repair never raises
        logger.error("[A2A] board checkpoint repair failed: %s", err)
        return False


def _read_legacy_tasks_json(tasks_path) -> Optional[Dict[str, Any]]:
    """Parse the legacy tasks JSON; None when missing or unparseable."""
    if tasks_path is None or not Path(tasks_path).is_file():
        return None
    try:
        raw = json.loads(Path(tasks_path).read_text(encoding="utf-8"))
    except Exception:  # noqa: BLE001
        return None
    if isinstance(raw, dict) and isinstance(raw.get("tasks"), list):
        return {"tasks": raw["tasks"]}
    if isinstance(raw, list):
        return {"tasks": raw}
    return None


def _pair_legacy_json_with_checkpoint(tasks_path, state: Dict[str, Any],
                                      version: int) -> None:
    """Rewrite the tasks JSON from the salvaged state, recording the
    checkpoint version it is paired with, so boot prefers the full
    salvaged snapshot (with bids/commits/proofs) over the JSON."""
    if tasks_path is None:
        return
    try:
        _atomic_write_text(Path(tasks_path), json.dumps({
            "tasks": state.get("tasks") or [],
            "saved_at": state.get("saved_at") or _now_ms(),
            "checkpoint_version": version,
        }))
    except Exception as err:  # noqa: BLE001
        logger.warning("[A2A] tasks JSON re-pairing after repair failed: %s",
                       err)


def _restore_board_state(fabric: Fabric, state: Dict[str, Any]) -> None:
    """Apply a board snapshot (tasks + bids + commits + proofs)."""
    tasks = state.get("tasks") or []
    items = tasks.values() if isinstance(tasks, dict) else tasks
    for task in items or []:
        if isinstance(task, dict) and task.get("task_id"):
            fabric.tasks[task["task_id"]] = task
    for bid in state.get("bids") or []:
        if isinstance(bid, dict) and bid.get("bid_id"):
            fabric.bids[bid["bid_id"]] = bid
    commits = state.get("commits") or {}
    if isinstance(commits, dict):
        for key, record in commits.items():
            if isinstance(record, dict):
                fabric.commits[key] = record
    for proof in state.get("proofs") or []:
        if isinstance(proof, dict) and proof.get("proof_id"):
            fabric.proofs[proof["proof_id"]] = proof


def _load_tasks(fabric: Fabric) -> None:
    """Restore task listings into a fresh fabric (boot path only).

    Boot sources: the workflow checkpoint snapshot (which also carries
    bids/commits/proofs — collections the JSON file never persisted)
    and the legacy tasks JSON file. Freshness is decided ONLY by the
    checkpoint store's monotonic version, never by payload wall-clock
    ``saved_at`` (a skewed or forged clock must not resurrect settled
    tasks or drop live ones):

    * JSON missing → the verified checkpoint is the only source.
    * JSON present and paired with the latest checkpoint (the JSON's
      ``checkpoint_version`` equals the checkpoint's version — the two
      were written by the same _save_tasks) → checkpoint wins (it
      carries the bids/commits/proofs the JSON lacks).
    * Every other case (legacy JSON with no version, checkpoint
      behind or ahead by any amount, JSON written by a save whose
      mirror failed) → the present JSON wins. A checkpoint ahead of
      the JSON is never trusted over it: a crash between the mirror
      and the JSON write loses at most that one save (the same loss
      class as any crash-before-save), while trusting an unpaired
      newer checkpoint would let a stale-but-validly-signed snapshot
      resurrect settled tasks.

    A corrupt persistence file on either path RAISES: boot recovery is
    fail-closed, never a silent empty board over existing state.
    """
    if not _tasks_persist_enabled():
        return
    checkpoint = _load_board_checkpoint()
    path = _tasks_persist_path()
    raw = None
    if path is not None and path.is_file():
        try:
            raw = json.loads(path.read_text(encoding="utf-8"))
        except Exception as err:
            raise RuntimeError(
                f"[A2A] task persistence file {path} is corrupt: "
                f"{err}") from err
    if checkpoint is not None:
        if raw is None:
            _restore_board_state(fabric, checkpoint.state)
            _note_persisted_board_ids(fabric)
            return
        json_version = (raw.get("checkpoint_version")
                        if isinstance(raw, dict) else None)
        if (isinstance(json_version, int)
                and not isinstance(json_version, bool)
                and checkpoint.version == json_version):
            _restore_board_state(fabric, checkpoint.state)
            _note_persisted_board_ids(fabric)
            return
    if raw is not None:
        tasks = raw.get("tasks") if isinstance(raw, dict) else raw
        items = tasks.values() if isinstance(tasks, dict) else tasks
        if items:
            for task in items:
                if isinstance(task, dict) and task.get("task_id"):
                    fabric.tasks[task["task_id"]] = task
    if not fabric.tasks:
        # Last boot source: the Postgres backstop (board_pg). Only
        # consulted when the local sources yielded no tasks at all.
        pg_state = _load_board_from_pg()
        if pg_state is not None:
            _restore_board_state(fabric, pg_state)
    _note_persisted_board_ids(fabric)


def _load_board_from_pg() -> Optional[Dict[str, Any]]:
    try:
        from sincor2 import board_pg
        loaded = board_pg.load_latest()
    except Exception as err:  # noqa: BLE001 - never fatal at boot
        logger.warning("[A2A] board Postgres backstop unavailable: %s", err)
        return None
    if not loaded:
        return None
    version, state = loaded
    logger.warning(
        "[A2A] board restored from the Postgres backstop (snapshot v%s): "
        "%d tasks, %d bids", version, len(state.get("tasks") or []),
        len(state.get("bids") or []))
    return state


_BOARD_TERMINAL_TASK_STATES = frozenset({"settled", "failed", "expired"})
_BOARD_RETENTION_MAX_DEFAULT = 5000


def _board_retention_days() -> float:
    """SINCOR_BOARD_RETENTION_DAYS: keep terminal tasks this many days.
    Unset, blank, unparsable or <= 0 disables pruning (legacy behaviour)."""
    raw = (os.environ.get("SINCOR_BOARD_RETENTION_DAYS") or "").strip()
    if not raw:
        return 0.0
    try:
        days = float(raw)
    except ValueError:
        logger.warning(
            "[A2A] SINCOR_BOARD_RETENTION_DAYS not a number (%r); "
            "board retention disabled", raw)
        return 0.0
    return days if days > 0 else 0.0


def _board_retention_max_per_save() -> int:
    raw = (os.environ.get("SINCOR_BOARD_RETENTION_MAX_PER_SAVE") or "").strip()
    try:
        limit = int(raw) if raw else _BOARD_RETENTION_MAX_DEFAULT
    except ValueError:
        limit = _BOARD_RETENTION_MAX_DEFAULT
    return max(1, limit)


def _task_closed_ms(task: Dict[str, Any]) -> int:
    for field in ("settled_at", "expired_at", "created_at"):
        try:
            value = int(task.get(field) or 0)
        except (TypeError, ValueError):
            value = 0
        if value > 0:
            return value
    return 0


def _prune_board_retention(merged: Dict[str, Dict[str, Any]],
                           fabric: "Fabric", now_ms: int) -> int:
    """Drop terminal tasks (and their dependent records) older than the
    retention window from the merged board and from this instance's
    memory. The pruned ids are removed from ``fabric`` so the end-of-save
    ``_persisted_board_ids`` snapshot no longer lists them; the next
    reload then treats them (still present in an older JSON/checkpoint)
    as records this instance deleted, so they are not resurrected.
    Returns the number of tasks pruned. Never raises.
    """
    days = _board_retention_days()
    if days <= 0:
        return 0
    try:
        cutoff_ms = now_ms - int(days * 86_400_000)
        limit = _board_retention_max_per_save()
        tasks = merged.get("tasks") or {}
        removed = []
        for key, task in list(tasks.items()):
            if len(removed) >= limit:
                break
            if not isinstance(task, dict):
                continue
            if task.get("state") not in _BOARD_TERMINAL_TASK_STATES:
                continue
            closed_ms = _task_closed_ms(task)
            if closed_ms and closed_ms < cutoff_ms:
                del tasks[key]
                fabric.tasks.pop(key, None)
                removed.append(key)
        if not removed:
            return 0
        gone = set(removed)
        dependents = 0
        for coll in ("bids", "commits", "proofs"):
            records = merged.get(coll) or {}
            mine = getattr(fabric, coll, None)
            for rec_key, rec in list(records.items()):
                if isinstance(rec, dict) and rec.get("task_id") in gone:
                    del records[rec_key]
                    if mine is not None:
                        mine.pop(rec_key, None)
                    dependents += 1
        logger.info(
            "[A2A] board retention pruned %d terminal tasks and %d "
            "dependent records older than %s days",
            len(removed), dependents, days)
        return len(removed)
    except Exception as err:  # noqa: BLE001 - retention never blocks a save
        logger.warning("[A2A] board retention prune failed: %s", err)
        return 0


def _save_tasks(fabric: Fabric) -> None:
    """Write-through task persistence: a hash-bound checkpoint snapshot
    in the workflow state store, plus the legacy tasks JSON file
    (atomic tmp + os.replace).

    Call outside ``fabric.lock`` after a task mutation, mirroring
    ``_save_agents``. Never raises: a failed write is logged, never fatal.
    The checkpoint is mirrored FIRST and the JSON records the resulting
    monotonic ``checkpoint_version``, so boot can pair the two sources
    without trusting wall clocks (see _load_tasks). When the mirror
    fails the JSON is still written — with no version, which makes
    boot prefer the JSON over the now-stale checkpoint. The checkpoint
    snapshot additionally carries bids, commits, and proofs — an
    auction in flight at restart time keeps its bids, which the JSON
    file alone never persisted.

    Board retention (2026-12-22): terminal tasks (settled / failed /
    expired) older than ``SINCOR_BOARD_RETENTION_DAYS`` are dropped from
    the merged board and from memory before the state is built, so the
    JSON file, the checkpoint mirror and the Postgres backstop all stay
    bounded when the activity engine settles dozens of auctions an hour.
    Disabled by default (unset / <= 0). Non-terminal tasks are never
    pruned regardless of age.
    """
    if not _tasks_persist_enabled():
        return
    path = _tasks_persist_path()
    if path is None:
        return
    # W-201: locked reload-merge-save. The pre-W-201 save rewrote the
    # whole board from this instance's (possibly stale) snapshot with
    # no file lock and no reload, so a second instance's tasks, bids,
    # commits, and proofs were silently dropped. Now the save runs
    # under the sidecar flock: reload the fresh board (via _load_tasks
    # on a scratch fabric, so the checkpoint/JSON pairing rules decide
    # freshness exactly as at boot), merge — peer records survive,
    # this instance's records win on key conflict, records this
    # instance deleted since its last load/save stay deleted — fold
    # peer records back into the live working set, and only then run
    # the historical write sequence against the merged state: mirror
    # to the hash-bound checkpoint FIRST, then write the JSON
    # (atomically: pid-unique tmp + fsync + os.replace + dir fsync)
    # recording the resulting monotonic checkpoint_version. A reload
    # that fails closed (corrupt store) aborts the save instead of
    # overwriting checkpointed state with a stale snapshot; the save
    # still never raises.
    try:
        with _store_lock(path):
            fresh = Fabric()
            reload_ok = True
            try:
                _load_tasks(fresh)
            except Exception as err:
                logger.warning(
                    "[A2A] board reload before save failed: %s", err)
                # 2026-12-22: a failing reload used to abort the save.
                # That turned one bad checkpoint into a permanent
                # write outage (every save re-read it, every save
                # aborted). _load_board_checkpoint already attempted an
                # autorepair above; if we are still here the local
                # sources are unusable, so persist from memory (JSON +
                # Postgres backstop, no local checkpoint mirror this
                # cycle) and log loudly. Boot then prefers the JSON
                # (no checkpoint_version recorded) or Postgres.
                reload_ok = False
            known = getattr(fabric, "_persisted_board_ids", None) or {}
            merged: Dict[str, Dict[str, Any]] = {}
            for coll in ("tasks", "bids", "commits", "proofs"):
                mine = getattr(fabric, coll)
                if reload_ok:
                    deleted = set(known.get(coll) or set()) - set(mine)
                    combined = {k: v for k, v in getattr(fresh, coll).items()
                                if k not in deleted}
                else:
                    combined = {}
                combined.update(mine)
                merged[coll] = combined
                if reload_ok:
                    for key, record in combined.items():
                        mine.setdefault(key, record)
            saved_at = _now_ms()
            _prune_board_retention(merged, fabric, saved_at)
            state = {
                "tasks": list(merged["tasks"].values()),
                "bids": list(merged["bids"].values()),
                "commits": dict(merged["commits"]),
                "proofs": list(merged["proofs"].values()),
                "saved_at": saved_at,
            }
            checkpoint_version = (_mirror_board_to_checkpoint(state)
                                  if reload_ok else None)
            try:
                _atomic_write_text(
                    path,
                    json.dumps({"tasks": state["tasks"],
                                "saved_at": saved_at,
                                "checkpoint_version": checkpoint_version}),
                )
            except Exception as err:
                logger.warning("[A2A] task persist failed: %s", err)
                return
            try:
                from sincor2 import board_pg
                pg_version = board_pg.save_snapshot(state)
            except Exception as err:  # noqa: BLE001 - backstop never fatal
                logger.warning("[A2A] board Postgres backstop save failed: %s",
                               err)
                pg_version = None
            if not reload_ok:
                logger.error(
                    "[A2A] board SAVED IN DEGRADED MODE (reload failed): "
                    "%d tasks, %d bids written to JSON + Postgres v%s; "
                    "local checkpoint store not updated",
                    len(state["tasks"]), len(state["bids"]), pg_version)
            fabric._persisted_board_ids = {
                coll: set(records) for coll, records in merged.items()
            }
    except Exception as err:
        logger.warning("[A2A] task persist failed: %s", err)


def health_snapshot() -> Dict[str, Any]:
    fabric = get_fabric()
    ts = _now_ms()
    ttl_ms = HEARTBEAT_TTL_S * 1000
    # Boot-integrity hedge (Oct-11 registry wipe): registry_boot is set by
    # get_fabric() on the boot path. Fabrics built via reset_fabric() (tests)
    # never ran the check — default to safe values.
    registry_boot = getattr(fabric, "registry_boot", None) or {}
    restore = registry_boot.get("restore_integrity") or {}
    with fabric.lock:
        live = sum(1 for a in fabric.agents.values() if ts - int(a.get("last_heartbeat") or 0) <= ttl_ms)
        open_auctions = sum(1 for t in fabric.tasks.values() if t.get("state") in ("open", "auction"))
        return {
            "ready": True,
            # Flipped by the W-95 boot integrity check: a registry collapse
            # (over half the agents missing vs. last save) is critical for ops.
            "critical": restore.get("alarm") == "collapse",
            "detail": "inbound_register",
            "live_agents": live,
            "registered_agents": len(fabric.agents),
            "open_auctions": open_auctions,
            "probation_open": sum(1 for t in fabric.tasks.values() if not t.get("requires_merit") and t.get("state") in ("open", "auction")),
            "heartbeat_ttl_s": HEARTBEAT_TTL_S,
            "merit_threshold_axm": MERIT_THRESHOLD_AXM,
            "base_chain_id": BASE_CHAIN_ID,
            "registry_persistent": registry_boot.get("persistent"),
            "registry_restored_agents": registry_boot.get("restored_agents", 0),
            "registry_expected_agents": restore.get("expected"),
            "registry_restore_missing": restore.get("missing", 0),
            "registry_restore_alarm": restore.get("alarm"),
        }


def _http_error(message: str, status: int, **extra: Any):
    body = {"error": message, "status": status}
    body.update(extra)
    return jsonify(body), status


class RegistrationAuthError(Exception):
    """Re-registration without valid proof of control (maps to HTTP 403)."""


# Re-registration proof (G2.2): the owner of an existing agent record proves
# control of the registered wallet with an EIP-191 signature over the exact
# new record contents plus a freshness timestamp. Binding the full record
# (not just the agent_id) keeps the signature from becoming a bearer token
# that could authorize a different wallet/callback swap.
REREGISTRATION_DOMAIN = "SINCOR-A2A-REREGISTER-v1"
REGISTRATION_PROOF_FRESHNESS_MS = 5 * 60 * 1000


def _reregistration_message_from_parsed(parsed: Dict[str, Any], ts_ms: int) -> str:
    skills = json.dumps(parsed.get("skills") or [], sort_keys=True,
                        separators=(",", ":"))
    return "\n".join([
        REREGISTRATION_DOMAIN,
        "agent_id:%s" % parsed["agent_id"],
        "name:%s" % parsed.get("name", ""),
        "description:%s" % parsed.get("description", ""),
        "version:%s" % parsed.get("version", ""),
        "capability_tags:%s" % ",".join(parsed.get("capability_tags") or []),
        "skills:%s" % skills,
        "rpc_callback:%s" % parsed.get("rpc_callback", ""),
        "wallet:%s" % (parsed.get("wallet") or "").lower(),
        "chain_id:%s" % parsed.get("chain_id", ""),
        "sinc_stake:%s" % parsed.get("sinc_stake", 0),
        "ts:%d" % int(ts_ms),
    ])


def build_reregistration_message(body: Dict[str, Any], ts_ms: int) -> str:
    """Canonical challenge message a client signs to authorize re-registering
    an existing agent record. Normalizes exactly like the server (same
    function the write path uses), so both sides must produce byte-identical
    text. Raises ValueError on invalid registration bodies."""
    return _reregistration_message_from_parsed(_normalize_registration(body),
                                               ts_ms)


def _safe_url(value: Any) -> str:
    # W-82: hardened SSRF policy lives in card_sanitize (shared with
    # kya_registry). This wrapper preserves the historical call sites.
    return safe_url(value)


def _sanitize_card_text(value: Any, max_len: int) -> str:
    # W-82: single choke point for agent-card display fields.
    return sanitize_card_text(value, max_len)


def _normalize_registration(body: Dict[str, Any]) -> Dict[str, Any]:
    card = body.get("agent_card") if isinstance(body.get("agent_card"), dict) else None
    if card:
        for field in ("name", "description", "version"):
            if not card.get(field):
                raise ValueError(f"agent_card missing '{field}'")
        skills = card.get("skills") or []
        if not skills:
            raise ValueError("agent_card must include at least one skill")
        tags: List[str] = []
        for skill in skills:
            if not isinstance(skill, dict) or not skill.get("id") or not skill.get("name"):
                raise ValueError("each skill needs id and name")
            tags.append(_sanitize_card_text(skill.get("id"), SKILL_FIELD_MAX_LEN))
            tags.extend(_sanitize_card_text(t, TAG_MAX_LEN) for t in (skill.get("tags") or []))
        interfaces = card.get("supportedInterfaces") or []
        interface_url = str(interfaces[0].get("url") or "") if interfaces and isinstance(interfaces[0], dict) else ""
        return {
            # W-82: agent_id is sanitized at the choke point (defense in depth;
            # register_agent_record also allowlists it via _AGENT_ID_RE).
            "agent_id": sanitize_card_text(str(card.get("id") or ""), AGENT_ID_MAX_LEN) or _slug(str(card.get("name"))),
            "name": _sanitize_card_text(card["name"], NAME_MAX_LEN),
            "description": _sanitize_card_text(card.get("description") or "", DESCRIPTION_MAX_LEN),
            "version": _sanitize_card_text(card.get("version") or "0.0.0", VERSION_MAX_LEN),
            "capability_tags": sorted({t.lower() for t in tags if t}),
            "rpc_callback": _safe_url(body.get("agent_url") or interface_url),
            "wallet": str(card.get("wallet") or body.get("wallet") or ""),
            "chain_id": int(body.get("chain_id") or card.get("chain_id") or BASE_CHAIN_ID),
            "sinc_stake": int(body.get("sinc_stake") or 0),
            "skills": sanitize_skills(skills),
        }
    # W-82: agent_id is sanitized at the choke point (defense in depth;
    # register_agent_record also allowlists it via _AGENT_ID_RE).
    agent_id = (
        sanitize_card_text(str(body.get("agent_id") or ""), AGENT_ID_MAX_LEN).strip()
        or _slug(str(body.get("name") or ""))
    ).strip()
    if not agent_id:
        raise ValueError("agent_id is required")
    tags = body.get("capability_tags") or body.get("tags") or []
    if isinstance(tags, str):
        tags = [t.strip() for t in tags.split(",") if t.strip()]
    if not tags:
        raise ValueError("capability_tags required")
    clean_tags = sorted({
        t
        for t in (sanitize_card_text(t, TAG_MAX_LEN).lower() for t in tags)
        if t
    })
    return {
        "agent_id": agent_id,
        "name": _sanitize_card_text(body.get("name") or agent_id, NAME_MAX_LEN),
        "description": _sanitize_card_text(body.get("description") or "", DESCRIPTION_MAX_LEN),
        "version": _sanitize_card_text(body.get("version") or "0.1.0", VERSION_MAX_LEN),
        "capability_tags": clean_tags,
        "rpc_callback": _safe_url(body.get("rpc_callback") or body.get("agent_url")),
        "wallet": str(body.get("wallet") or ""),
        "chain_id": int(body.get("chain_id") or BASE_CHAIN_ID),
        "sinc_stake": int(body.get("sinc_stake") or 0),
        "skills": [{"id": t, "name": t} for t in clean_tags],
    }


def register_agent_record(body: Dict[str, Any],
                          _internal_reputation: Optional[float] = None) -> Dict[str, Any]:
    from sincor2.a2a_inbound_ext import register_agent_record as _impl
    return _impl(body, _internal_reputation=_internal_reputation)


def ensure_platform_agent() -> Dict[str, Any]:
    from sincor2.a2a_inbound_ext import ensure_platform_agent as _impl
    return _impl()


def register(app: Flask) -> bool:
    """Mount the inbound A2A blueprint — idempotent.

    Delegates to :func:`sincor2.a2a_inbound_ext.mount`, which skips
    re-registration when the ``a2a_inbound`` blueprint is already on
    *app*. Returns True when this call mounted the routes, False when
    they were already present.
    """
    from sincor2.a2a_inbound_ext import mount
    return mount(app)

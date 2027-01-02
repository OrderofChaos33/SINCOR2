"""Server-side SEAL authorization registry: consumed-nonce + revocation.

Until this module existed, SEAL's single-use promise had no server-side
enforcement reachable from the verification endpoints: the only replay
protection in the tree was the caller-supplied ``used_nonces`` set that
``authorized_dry_run`` requires its caller to pass in and persist
itself, and there was no revocation store anywhere.  The paid
``authorization-verify`` endpoint therefore reported single-use and
revocation as ``not_checked`` — honestly, but uselessly: a captured
record could be replayed to any verifier that did not supply the
nonce set, and SEAL's own endpoint could not tell.

This module is the store those endpoints now consult:

* One entry per authorization record, keyed by the record's
  scheme-independent ``record_id()`` (keccak256 of the canonical
  record bytes), carrying its nonce, consumption state, revocation
  state, and an append-only event history.
* ``consume()`` is atomic check-and-set: the load, the state check,
  the mutation, and the persist all happen under one flock, and the
  persist is temp-file + fsync + atomic replace (the repo's
  durable-store idiom, cf. the W-224 consumed-nonce ledger in
  ``buyback_executor``).  A second consumption of the same record —
  from any process sharing the file — raises ``AuthorizationError``.
* Revocation is a first-class state: a revoked record can never be
  consumed, and a consumed record can still be revoked after the fact
  (the revocation is recorded; the consumption stands in history).
* Fail closed: a present-but-malformed registry file raises
  ``SealRegistryError`` on every operation.  It is never silently
  treated as an empty registry — that would un-spend every record.

Storage is a JSON file whose path resolves as: explicit constructor
argument, else ``SEAL_REGISTRY_PATH``, else
``~/.sincor/seal-registry.json``.  ``SEAL_REGISTRY_PATH=off`` disables
the store (endpoints then fall back to their honest ``not_checked``
reporting).  The file lives outside the repository and holds no key
material — record ids, nonces, timestamps, and reasons only.

Durability note: the store is exactly as durable as its filesystem.
On an ephemeral deployment filesystem it resets with the deployment;
production wants ``SEAL_REGISTRY_PATH`` pointed at a persistent
volume (see docs/ops/SEAL_KEYSTORE_RUNBOOK.md).
"""

from __future__ import annotations

import json
import logging
import os
import time
from typing import Any, Callable, Dict, Optional

from sincor2.onchain.fee_authorization import AuthorizationError

logger = logging.getLogger("sincor.seal.registry")

#: Environment variable naming the registry file.
ENV_REGISTRY_PATH = "SEAL_REGISTRY_PATH"

#: Default registry location (outside the repository).
DEFAULT_REGISTRY_PATH = "~/.sincor/seal-registry.json"

_REGISTRY_VERSION = 1

#: Sentinel for "resolve the default registry" in endpoint signatures.
USE_DEFAULT_REGISTRY = object()


class SealRegistryError(RuntimeError):
    """The registry file exists but cannot be trusted.  Fail closed."""


def resolve_registry_path(explicit: Optional[str] = None) -> Optional[str]:
    """Where the registry file lives, most specific first: explicit
    argument, ``SEAL_REGISTRY_PATH``, then the default path.
    ``SEAL_REGISTRY_PATH=off`` (or an explicit "off") disables the
    store and returns None."""
    raw = explicit if explicit is not None else os.environ.get(
        ENV_REGISTRY_PATH, "")
    raw = (raw or "").strip()
    if raw.lower() == "off":
        return None
    if raw:
        return os.path.expanduser(raw)
    return os.path.expanduser(DEFAULT_REGISTRY_PATH)


class SealRegistry:
    """A file-backed consumed-nonce / revocation registry.

    One instance is a handle on one file; cross-process atomicity
    comes from the flock taken on every operation, not from the
    instance, so constructing a fresh handle per request is safe.
    """

    def __init__(self, path: str):
        if not path:
            raise SealRegistryError("registry path is required")
        self.path = os.path.expanduser(path)

    # --- storage primitives -------------------------------------------------

    def _load(self) -> Dict[str, Any]:
        """Read the registry document.  Missing file = empty registry.
        A present-but-malformed file raises — fail closed, always."""
        if not os.path.exists(self.path):
            return {"version": _REGISTRY_VERSION, "entries": {}}
        try:
            with open(self.path, "r", encoding="utf-8") as fh:
                data = json.load(fh)
        except (OSError, json.JSONDecodeError) as exc:
            raise SealRegistryError(
                f"seal registry {self.path} is unreadable: {exc}")
        if not isinstance(data, dict) \
                or data.get("version") != _REGISTRY_VERSION \
                or not isinstance(data.get("entries"), dict):
            raise SealRegistryError(
                f"seal registry {self.path} has unexpected shape")
        return data

    def _persist(self, data: Dict[str, Any]) -> None:
        """Temp file + fsync + atomic replace + directory fsync."""
        directory = os.path.dirname(os.path.abspath(self.path))
        os.makedirs(directory, exist_ok=True)
        tmp = f"{self.path}.tmp.{os.getpid()}"
        with open(tmp, "w", encoding="utf-8") as fh:
            json.dump(data, fh, indent=2, sort_keys=True)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp, self.path)
        dir_fd = os.open(directory, os.O_RDONLY)
        try:
            os.fsync(dir_fd)
        finally:
            os.close(dir_fd)

    def _transact(self, fn: Callable[[Dict[str, Any]], Any],
                  *, write: bool) -> Any:
        """Run ``fn(entries)`` under the registry's exclusive flock.
        With ``write=True`` the document is persisted after ``fn``
        returns (and only then — an exception inside ``fn`` persists
        nothing)."""
        import fcntl

        directory = os.path.dirname(os.path.abspath(self.path))
        os.makedirs(directory, exist_ok=True)
        lock_fd = os.open(self.path + ".lock", os.O_CREAT | os.O_RDWR,
                          0o644)
        try:
            fcntl.flock(lock_fd, fcntl.LOCK_EX)
            data = self._load()
            result = fn(data["entries"])
            if write:
                self._persist(data)
            return result
        finally:
            try:
                fcntl.flock(lock_fd, fcntl.LOCK_UN)
            finally:
                os.close(lock_fd)

    # --- entry helpers ------------------------------------------------------

    @staticmethod
    def _blank_entry(record: Any) -> Dict[str, Any]:
        return {
            "record_id": record.record_id(),
            "nonce": record.nonce,
            "authorization_hash": record.auth_hash_hex(),
            "consumed_at": None,
            "consumed_by": None,
            "revoked_at": None,
            "revoke_reason": None,
            "history": [],
        }

    @staticmethod
    def _public_view(entry: Optional[Dict[str, Any]]) -> Dict[str, Any]:
        """The status view endpoints report: derived from one entry
        (or from its absence)."""
        if entry is None:
            return {"state": "unused", "single_use": "unused",
                    "revocation": "not_revoked",
                    "consumed_at": None, "revoked_at": None,
                    "revoke_reason": None}
        consumed = entry.get("consumed_at") is not None
        revoked = entry.get("revoked_at") is not None
        return {
            "state": ("revoked" if revoked else
                      "consumed" if consumed else "unused"),
            "single_use": "consumed" if consumed else "unused",
            "revocation": "revoked" if revoked else "not_revoked",
            "consumed_at": entry.get("consumed_at"),
            "revoked_at": entry.get("revoked_at"),
            "revoke_reason": entry.get("revoke_reason"),
        }

    # --- public API ---------------------------------------------------------

    def status(self, record: Any) -> Dict[str, Any]:
        """Current single-use / revocation status of one record."""
        rid = record.record_id()

        def _read(entries: Dict[str, Any]) -> Dict[str, Any]:
            return self._public_view(entries.get(rid))

        view = self._transact(_read, write=False)
        view["record_id"] = rid
        view["nonce"] = record.nonce
        return view

    def consume(self, record: Any, *, actor: Optional[str] = None
                ) -> Dict[str, Any]:
        """Atomically mark ``record`` consumed.  Raises
        AuthorizationError when the record is already consumed or is
        revoked — a second presentation authorizes nothing."""
        rid = record.record_id()
        now = int(time.time())

        def _consume(entries: Dict[str, Any]) -> Dict[str, Any]:
            entry = entries.get(rid)
            if entry is not None and entry.get("revoked_at") is not None:
                raise AuthorizationError(
                    f"authorization {rid[:18]} is revoked: "
                    f"{entry.get('revoke_reason') or 'no reason recorded'}")
            if entry is not None and entry.get("consumed_at") is not None:
                raise AuthorizationError(
                    f"authorization {rid[:18]} already consumed at "
                    f"{entry['consumed_at']}: single-use records cannot "
                    f"be presented twice")
            if entry is None:
                entry = self._blank_entry(record)
                entries[rid] = entry
            entry["consumed_at"] = now
            entry["consumed_by"] = actor
            entry["history"].append(
                {"event": "consumed", "at": now, "actor": actor})
            return dict(entry)

        entry = self._transact(_consume, write=True)
        logger.info("seal registry: consumed %s (actor=%s)",
                    rid[:18], actor)
        return entry

    def revoke(self, record: Any, *, reason: str = "",
               actor: Optional[str] = None) -> Dict[str, Any]:
        """Revoke ``record``.  Revoking an unseen record creates its
        entry (a record can be revoked before it is ever presented);
        revoking a consumed record records the revocation alongside
        the consumption — history is never rewritten."""
        rid = record.record_id()
        now = int(time.time())

        def _revoke(entries: Dict[str, Any]) -> Dict[str, Any]:
            entry = entries.get(rid)
            if entry is None:
                entry = self._blank_entry(record)
                entries[rid] = entry
            if entry.get("revoked_at") is None:
                entry["revoked_at"] = now
                entry["revoke_reason"] = reason or None
                entry["history"].append(
                    {"event": "revoked", "at": now, "actor": actor,
                     "reason": reason or None})
            return dict(entry)

        entry = self._transact(_revoke, write=True)
        logger.info("seal registry: revoked %s (actor=%s)", rid[:18], actor)
        return entry

    def entry(self, record: Any) -> Optional[Dict[str, Any]]:
        """The full stored entry for one record, or None."""
        rid = record.record_id()

        def _read(entries: Dict[str, Any]) -> Optional[Dict[str, Any]]:
            found = entries.get(rid)
            return dict(found) if found is not None else None

        return self._transact(_read, write=False)


# --- endpoint-facing resolution ----------------------------------------------

_REGISTRY_CACHE: Dict[str, SealRegistry] = {}


def resolve_registry(explicit: Any = USE_DEFAULT_REGISTRY
                     ) -> Optional[SealRegistry]:
    """Resolve the registry an endpoint should consult.

    ``explicit`` may be a SealRegistry (used as-is), None (store
    disabled — the caller reports ``not_checked`` honestly), a path
    string, or the USE_DEFAULT_REGISTRY sentinel (resolve from the
    environment / default path).  Handles are cached per path; the
    flock in SealRegistry, not the handle, carries the atomicity.
    """
    if isinstance(explicit, SealRegistry):
        return explicit
    if explicit is None:
        return None
    path = resolve_registry_path(
        explicit if isinstance(explicit, str) else None)
    if path is None:
        return None
    cached = _REGISTRY_CACHE.get(path)
    if cached is None:
        cached = SealRegistry(path)
        _REGISTRY_CACHE[path] = cached
    return cached

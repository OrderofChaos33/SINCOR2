"""OBS-02 provisioning actor — gap G3 (OBS-02-METERING-SPEC.md section 5).

Part 1 of the OBS-02 billing-integrity pack defines a deployment's
lifecycle as ordinary entries on its own audit chain, written by the
provisioning actor (``agent_id = "sincor-provisioning"``):

* ``deployment.registered``   — start; its ``timestamp_ms`` is the
  registration time.
* ``deployment.deregistered`` — stop; its ``timestamp_ms`` is the stop
  time.
* ``deployment.heartbeat``    — optional; marks an idle-but-live
  deployment as active in a month where it produced no agent actions.

Before this module, nothing in the repo wrote any of those entries, and
capture itself was flag-gated (``SINCOR_AUDIT_TRAIL_ENABLED``, default
off) with only named integration points in ``audit_trail.py``. This
module is the provisioning flow that closes G3:

* :func:`provision_deployment` opens/creates the chain as
  ``AuditTrail(log_path, enabled=True, deployment_id=...)`` —
  provisioning is the actor that turns capture ON for this deployment,
  explicitly, regardless of the global flag — and writes the
  registration entry as the chain's first entry.
* :func:`deregister_deployment` and :func:`emit_heartbeat` append the
  other two lifecycle entries through the same bound trail.

Every lifecycle write goes through :meth:`AuditTrail.record`, so
hashing, Ed25519 signing (key loaded from ``SINCOR_AUDIT_SIGNING_KEY``
at record time), and the G1 ``deployment_id`` stamp stay uniform with
every other chain entry. Timestamps are injectable (``timestamp_ms``)
because billing derivation needs deterministic months.

Failure discipline — all guard violations raise :class:`ProvisioningError`
and write nothing:

* Provisioning a chain that already contains a ``deployment.registered``
  entry (double provisioning is an operator bug; fail loudly instead of
  writing a second registration the meter would have to arbitrate).
* Deregistering or heartbeating a chain with no registration entry
  (cannot stop / ping what never started).
* Deregistering or heartbeating an already-deregistered chain.
* Acting on a chain whose stamped ``deployment_id`` belongs to a
  different deployment (appending would fork the chain's identity and
  make :func:`audit_trail.deployment_id_of` raise on every later read).
"""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
from typing import Any, Dict, List, Optional

from sincor2.obs_skus.audit_trail import AuditTrail, deployment_id_of

# ---------------------------------------------------------------------------
# Constants
# ---------------------------------------------------------------------------

PROVISIONING_AGENT_ID = "sincor-provisioning"

ACTION_REGISTERED = "deployment.registered"
ACTION_DEREGISTERED = "deployment.deregistered"
ACTION_HEARTBEAT = "deployment.heartbeat"

STATE_UNREGISTERED = "unregistered"
STATE_REGISTERED = "registered"
STATE_DEREGISTERED = "deregistered"


class ProvisioningError(RuntimeError):
    """A lifecycle operation was attempted against a chain whose current
    lifecycle state forbids it (see the module docstring). The operation
    wrote nothing; the chain is unchanged."""


@dataclass(frozen=True)
class ProvisioningRecord:
    """Receipt for a successful :func:`provision_deployment`.

    ``verify_key_fp`` is the verify-key fingerprint of the chain's
    signing key as seen on the registered entry — the first 16 hex
    chars of the entry's ``verify_key`` (Part 1 identity table) — or
    ``None`` when the chain is unsigned (no
    ``SINCOR_AUDIT_SIGNING_KEY`` configured at record time).
    ``registered_at_ms`` is the registration entry's ``timestamp_ms``.
    """

    customer_id: str
    deployment_id: str
    chain_path: str
    verify_key_fp: Optional[str]
    registered_at_ms: int


# ---------------------------------------------------------------------------
# Lifecycle state derivation
# ---------------------------------------------------------------------------


def current_lifecycle_state(entries: List[Dict[str, Any]]) -> str:
    """Derive a chain's lifecycle state from its entry stream.

    Returns one of ``"unregistered"`` / ``"registered"`` /
    ``"deregistered"``: the state is ``registered`` once the first
    ``deployment.registered`` entry appears, and ``deregistered`` once
    the first ``deployment.deregistered`` entry appears AFTER that
    registration (a deregistration seen before any registration does
    not stop a deployment that never started, matching the metering
    spec's DEREGISTERED derivation). The provisioner uses this for its
    guards; the meter reuses the same concept.
    """
    registered = False
    for entry in entries:
        action = entry.get("action")
        if not registered:
            if action == ACTION_REGISTERED:
                registered = True
        elif action == ACTION_DEREGISTERED:
            return STATE_DEREGISTERED
    return STATE_REGISTERED if registered else STATE_UNREGISTERED


def _verify_key_fp(entry: Dict[str, Any]) -> Optional[str]:
    """Fingerprint of an entry's verify key: first 16 hex chars, or
    None when the entry is unsigned (Part 1 identity table)."""
    vk = entry.get("verify_key")
    return vk[:16] if vk else None


def _open_trail(deployment_id: str, log_path: Any) -> AuditTrail:
    """Open the chain for one deployment with capture explicitly ON.

    Provisioning never defers to the global
    ``SINCOR_AUDIT_TRAIL_ENABLED`` flag: being provisioned IS the
    decision that this deployment's capture is on.
    """
    return AuditTrail(Path(log_path), enabled=True, deployment_id=deployment_id)


def _guard_chain_identity(entries: List[Dict[str, Any]], deployment_id: str) -> None:
    """Refuse to write lifecycle entries for ``deployment_id`` onto a
    chain already stamped with a different deployment's id.

    Legacy (unstamped) entries carry no identity and do not block.
    Conflicting stamps within the chain itself surface as the
    ``ValueError`` from :func:`deployment_id_of` — also a loud failure,
    raised before anything is written.
    """
    stamped = deployment_id_of(entries)
    if stamped is not None and stamped != deployment_id:
        raise ProvisioningError(
            f"chain is stamped with deployment_id {stamped!r}, "
            f"not {deployment_id!r}; refusing to write lifecycle entries"
        )


def _record_lifecycle(
    trail: AuditTrail,
    action: str,
    deployment_id: str,
    timestamp_ms: Optional[int],
    extra_detail: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    detail: Dict[str, Any] = {"deployment_id": deployment_id}
    if extra_detail:
        detail.update(extra_detail)
    entry = trail.record(
        agent_id=PROVISIONING_AGENT_ID,
        action=action,
        detail=detail,
        timestamp_ms=timestamp_ms,
    )
    if entry is None:  # pragma: no cover - trail is constructed enabled=True
        raise ProvisioningError(
            f"audit trail refused to record {action} for {deployment_id!r}"
        )
    return entry


# ---------------------------------------------------------------------------
# Provisioning operations
# ---------------------------------------------------------------------------


def provision_deployment(
    customer_id: str,
    deployment_id: str,
    log_path: Any,
    *,
    timestamp_ms: Optional[int] = None,
) -> ProvisioningRecord:
    """Provision one OBS-02 deployment: open/create its audit chain and
    write the ``deployment.registered`` entry as the chain's first entry
    (seq 0 on a fresh chain).

    The entry's detail carries at least ``customer_id`` and
    ``deployment_id``; its ``timestamp_ms`` (injectable via
    ``timestamp_ms``) is the registration time the meter bills from.

    Raises :class:`ProvisioningError` — writing nothing — when the chain
    already contains a ``deployment.registered`` entry (double
    provisioning is an operator bug) or is stamped with a different
    deployment's id. Raises ``ValueError`` for empty ``customer_id`` /
    ``deployment_id``.
    """
    if not customer_id or not deployment_id:
        raise ValueError("customer_id and deployment_id are required")
    trail = _open_trail(deployment_id, log_path)
    entries = trail.entries()
    _guard_chain_identity(entries, deployment_id)
    if any(e.get("action") == ACTION_REGISTERED for e in entries):
        raise ProvisioningError(
            f"deployment {deployment_id!r} is already registered on chain "
            f"{str(trail.log_path)!r}; refusing to write a second "
            f"deployment.registered entry"
        )
    entry = _record_lifecycle(
        trail,
        ACTION_REGISTERED,
        deployment_id,
        timestamp_ms,
        extra_detail={"customer_id": customer_id},
    )
    return ProvisioningRecord(
        customer_id=customer_id,
        deployment_id=deployment_id,
        chain_path=str(trail.log_path),
        verify_key_fp=_verify_key_fp(entry),
        registered_at_ms=int(entry["timestamp_ms"]),
    )


def deregister_deployment(
    deployment_id: str,
    log_path: Any,
    *,
    timestamp_ms: Optional[int] = None,
) -> Dict[str, Any]:
    """Append ``deployment.deregistered`` to a registered deployment's
    chain and return the written entry. Its ``timestamp_ms`` is the
    stop time.

    Raises :class:`ProvisioningError` — writing nothing — when the
    chain has no registration entry (cannot stop what never started),
    when the deployment is already deregistered, or when the chain is
    stamped with a different deployment's id.
    """
    if not deployment_id:
        raise ValueError("deployment_id is required")
    trail = _open_trail(deployment_id, log_path)
    entries = trail.entries()
    _guard_chain_identity(entries, deployment_id)
    state = current_lifecycle_state(entries)
    if state == STATE_UNREGISTERED:
        raise ProvisioningError(
            f"deployment {deployment_id!r} has no deployment.registered "
            f"entry on chain {str(trail.log_path)!r}; cannot deregister "
            f"what never started"
        )
    if state == STATE_DEREGISTERED:
        raise ProvisioningError(
            f"deployment {deployment_id!r} is already deregistered on "
            f"chain {str(trail.log_path)!r}"
        )
    return _record_lifecycle(trail, ACTION_DEREGISTERED, deployment_id, timestamp_ms)


def emit_heartbeat(
    deployment_id: str,
    log_path: Any,
    *,
    timestamp_ms: Optional[int] = None,
) -> Dict[str, Any]:
    """Append ``deployment.heartbeat`` to a live deployment's chain and
    return the written entry — the explicit activity marker for an
    idle-but-live deployment (Part 1 activity rule).

    Raises :class:`ProvisioningError` — writing nothing — when the
    chain is not registered or is already deregistered, or when the
    chain is stamped with a different deployment's id.
    """
    if not deployment_id:
        raise ValueError("deployment_id is required")
    trail = _open_trail(deployment_id, log_path)
    entries = trail.entries()
    _guard_chain_identity(entries, deployment_id)
    state = current_lifecycle_state(entries)
    if state == STATE_UNREGISTERED:
        raise ProvisioningError(
            f"deployment {deployment_id!r} has no deployment.registered "
            f"entry on chain {str(trail.log_path)!r}; cannot heartbeat "
            f"an unregistered deployment"
        )
    if state == STATE_DEREGISTERED:
        raise ProvisioningError(
            f"deployment {deployment_id!r} is deregistered on chain "
            f"{str(trail.log_path)!r}; cannot heartbeat a stopped deployment"
        )
    return _record_lifecycle(trail, ACTION_HEARTBEAT, deployment_id, timestamp_ms)

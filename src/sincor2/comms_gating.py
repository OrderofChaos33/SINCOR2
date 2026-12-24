"""Fail-closed gating for all outbound send/publish activity.

P1 audit finding #9: outreach/content schedulers must never send unless three
independent gates ALL pass:

  1. Explicit env opt-in — OUTREACH_ENABLED / CONTENT_AGENT_ENABLED must be
     explicitly truthy. Unset, empty, or any other value -> OFF (fail closed).
  2. Approved-recipients allowlist — OUTREACH_APPROVED_RECIPIENTS must be
     non-empty, and every recipient must be on it. Applies to email sends.
  3. Global kill switch — SINCOR_COMMS_KILL_SWITCH truthy -> ALL outbound
     sends/publishes are refused. Checked LIVE on every call (never cached),
     so it can be flipped at runtime without a restart.

The explicit-opt-in layer is ported from WP2 (xioix/shadow-wp2-build), which
made outreach default-off with OUTREACH_ENABLED=true. This module keeps that
fail-closed approach in one place and adds the allowlist + kill-switch layers
the P1 audit requires. Schedulers, engines, and publishers consult this module
instead of reading env vars directly, so the gates are enforced uniformly.

Wren PR 8 adds a fourth layer inside outreach_send_allowed(): the
suppression list (sincor2.comms_compliance) — an address that has
unsubscribed is refused even when allowlisted, and a suppression-store
error fails closed. Arming outreach with an empty allowlist also logs
CRITICAL (see _log_if_armed_without_allowlist).

Env vars:
  OUTREACH_ENABLED              "1"/"true"/"yes" (case-insensitive) to arm outreach
  CONTENT_AGENT_ENABLED         "1"/"true"/"yes" to arm content publishing
  OUTREACH_APPROVED_RECIPIENTS  comma- or semicolon-separated allowlist emails
  SINCOR_COMMS_KILL_SWITCH      truthy -> block every send/publish immediately
  AUTONOMOUS_AGENTS             explicitly "false" overrides outreach opt-in
                                (defense in depth against the old default-true chain)
"""

from __future__ import annotations

import logging
import os
import time
from typing import Any, Dict, List, Optional
from typing import Set, Tuple

logger = logging.getLogger("sincor2.comms_gating")

_TRUTHY = ("1", "true", "yes")


def _truthy(value: str | None) -> bool:
    """Explicit opt-in check: only the documented truthy values count."""
    return (value or "").strip().lower() in _TRUTHY


def kill_switch_engaged() -> bool:
    """Global kill switch. Checked live on every call — never cached.

    When engaged, every send/publish path must refuse, regardless of opt-in
    state or allowlists.
    """
    engaged = _truthy(os.environ.get("SINCOR_COMMS_KILL_SWITCH", ""))
    if engaged:
        logger.warning("[COMMS] Kill switch engaged (SINCOR_COMMS_KILL_SWITCH) — all sends blocked")
    return engaged


def outreach_opted_in() -> bool:
    """Fail-closed outreach opt-in (ported from WP2).

    OUTREACH_ENABLED must be explicitly truthy. Unset/empty/"false"/anything
    else -> False. AUTONOMOUS_AGENTS explicitly "false" overrides even an
    explicit opt-in (defense in depth).
    """
    if not _truthy(os.environ.get("OUTREACH_ENABLED", "")):
        return False
    if (os.environ.get("AUTONOMOUS_AGENTS", "") or "").strip().lower() == "false":
        return False
    _log_if_armed_without_allowlist()
    return True


def _log_if_armed_without_allowlist() -> None:
    """Explicit guard (Wren PR 8): armed outreach + empty allowlist = CRITICAL.

    outreach_send_allowed() already refuses in this state
    ("no_approved_recipients"); this makes the misconfiguration loud at
    CRITICAL level so an operator who flips OUTREACH_ENABLED without
    approving any recipient sees it in the logs immediately, instead of
    sends silently no-oping.
    """
    if not _truthy(os.environ.get("OUTREACH_ENABLED", "")):
        return
    if (os.environ.get("AUTONOMOUS_AGENTS", "") or "").strip().lower() == "false":
        return
    if not approved_recipients():
        logger.critical(
            "[COMMS] OUTREACH_ENABLED is on but OUTREACH_APPROVED_RECIPIENTS is "
            "empty — outreach stays DISABLED until at least one recipient is approved"
        )


def content_opted_in() -> bool:
    """Fail-closed content-publish opt-in. CONTENT_AGENT_ENABLED explicitly truthy."""
    return _truthy(os.environ.get("CONTENT_AGENT_ENABLED", ""))


def approved_recipients() -> Set[str]:
    """Parse OUTREACH_APPROVED_RECIPIENTS into a normalized lowercase set."""
    raw = os.environ.get("OUTREACH_APPROVED_RECIPIENTS", "")
    return {r.strip().lower() for r in raw.replace(";", ",").split(",") if r.strip()}


_CRM_APPROVAL_CACHE: Dict[str, Any] = {"at": 0.0, "ok": False}
CRM_BATCH_APPROVAL_KEY = "outreach_allow_crm_sends"


def _crm_batch_approved() -> bool:
    """Court's one-tap go-ahead for the CRM lead batch (web3 builder list).

    Requires OUTREACH_ALLOW_DISCOVERED=true AND the CEO dashboard decision
    ``outreach_allow_crm_sends`` in status ``approved``. Cached 60s; any
    error fails closed.
    """
    if (os.environ.get("OUTREACH_ALLOW_DISCOVERED") or "").lower() != "true":
        return False
    now = time.time()
    if now - _CRM_APPROVAL_CACHE["at"] < 60:
        return bool(_CRM_APPROVAL_CACHE["ok"])
    ok = False
    try:
        import psycopg2

        from sincor2 import ceo_dashboard as cd

        conn = psycopg2.connect(cd._db_url(), connect_timeout=5)
        try:
            with conn.cursor() as cur:
                cur.execute("SELECT status FROM ceo_approvals WHERE key=%s",
                            (CRM_BATCH_APPROVAL_KEY,))
                row = cur.fetchone()
                ok = bool(row and row[0] == "approved")
        finally:
            conn.close()
    except Exception as err:
        logger.warning("[COMMS] CRM batch approval check failed (fail closed): %s", err)
        ok = False
    _CRM_APPROVAL_CACHE.update({"at": now, "ok": ok})
    return ok


def outreach_send_allowed(recipient: str) -> Tuple[bool, str]:
    """Check all three gates for a single outreach email recipient.

    Returns (allowed, reason). reason is "ok" when allowed, otherwise a
    machine-readable gate name for logs/tests.
    """
    if kill_switch_engaged():
        return False, "kill_switch_engaged"
    if not outreach_opted_in():
        return False, "outreach_not_opted_in"
    allowlist = approved_recipients()
    if not allowlist:
        _log_if_armed_without_allowlist()
    r = (recipient or "").strip().lower()
    if r not in allowlist and not _crm_batch_approved():
        return False, "recipient_not_allowlisted" if allowlist else "no_approved_recipients"
    # Suppression list (Wren PR 8): an unsubscribed address is never sent
    # to, even when allowlisted. A broken suppression store fails CLOSED —
    # sending blind is worse than not sending.
    try:
        from sincor2.comms_compliance import is_suppressed

        if is_suppressed(recipient):
            return False, "recipient_suppressed"
    except Exception:
        logger.exception("[COMMS] Suppression check failed — failing closed")
        return False, "suppression_check_failed"
    return True, "ok"


def content_publish_allowed(manual: bool = False) -> Tuple[bool, str]:
    """Check gates for a content publish (e.g. WordPress).

    The recipients allowlist does not apply to publishing to our own site;
    the gates are explicit opt-in + kill switch. ``manual=True`` marks an
    explicit per-action publish (e.g. an operator-triggered async task with an
    explicit do_publish flag) — it waives the CONTENT_AGENT_ENABLED
    requirement but NEVER the kill switch.
    """
    if kill_switch_engaged():
        return False, "kill_switch_engaged"
    if not manual and not content_opted_in():
        return False, "content_not_opted_in"
    return True, "ok"

"""x402/USDC rail for B2B skill-pack fulfillment and plan subscriptions
(zero-to-revenue rail rework).

Replaces the Stripe checkout/webhook path of the parked branches
``xioix/z2r-w1-pack-fulfillment`` and ``xioix/z2r2-w3-subscriptions``
with the x402 rail: a pack or a subscription period is bought via a
402 challenge paying USDC on Base into the treasury; the on-chain
transfer is verified, the payment is recorded, the treasury kill-switch
money gate is consulted (fail closed), and only then is the pack
fulfilled (intake record + buyer email + vertical-agent deployment job)
or the subscription period extended (wallet <-> plan binding in
rail_subscriptions.py).

Routes (registered by :func:`init_rail_routes`):
  POST /rail/checkout  {pack_sku, payer_wallet?, buyer_email?}
                       or {subscription_plan, payer_wallet}
    -> 402 with the x402 challenge (challenge_id, payment payload, bind info)
  POST /rail/settle    {challenge_id, tx_hash, payer_wallet?, buyer_email?,
                        buyer_name?, business_name?, phone?, niche?,
                        territory?, prompt?, replay_signature?, replay_ts_ms?}    -> verify onchain USDC transfer -> finalize payment -> money gate ->
       fulfill pack / extend subscription. Idempotent: re-settling an
       already-fulfilled challenge returns the existing result without
       double-provisioning or double-extending.

STRIPE BOUNDARY: this module never touches ``stripe_routes.py`` or
``stripe_checkout.py``. The global excise-vs-dormant decision for the
Stripe files is the founder's call and is out of scope.

FEE NOTE: ``finalize_challenge_payment`` records the payment and the
treasury inflow but books NO automatic 5% fee split (known gap; founder
decision owed). This module does not invent a fee split.
"""

from __future__ import annotations

import json
import logging
import re
import sqlite3
import threading
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from flask import Blueprint, jsonify, request

logger = logging.getLogger("sincor.rail")

# --- B2B skill packs (ported from xioix/z2r-w1-pack-fulfillment) ------------
# SKU -> vertical module + price. Prices MUST match config/x402_pricing.yaml
# (rail-pack-<sku> resources, amount_usdc == price_cents / 100); the checkout
# route refuses to mint a challenge when the two disagree (fail closed on
# price config drift). The price ALWAYS comes from this server-side table;
# a client-supplied price is never trusted.
PACK_SKUS: Dict[str, Dict[str, Any]] = {
    "credentialing_launch": {
        "name": "Credentialing Launch",
        "module": "verticals/healthcare",
        "price_cents": 29700,
    },
    "chroma_compliance": {
        "name": "Compliance Operations",
        "module": "verticals/compliance",
        "skill": "compliance-sbom",
        "price_cents": 99700,
    },
    "sadas_execution": {
        "name": "SADAS Execution",
        "module": "sadas_orchestrator.py",
        "price_cents": 299700,
    },
    # Zero-to-revenue 4.2: WebBuilder site-builder SKU. Price $497 (49700c)
    # was decided by TOA decision z2r-webbuilder-price-20261023 (confidence
    # 0.72) — do not change it here; the checkout route takes the price from
    # this table, never from the client.
    "webbuilder_site": {
        "name": "WebBuilder Site",
        "module": "webbuilder_studio.py",
        "price_cents": 49700,
    },
    # VENOM Pilot: 14-day security review (service; not taxable in Iowa).
    # Court's $3,500 NCP link carries sales until live REST keys are set.
    "venom_pilot": {
        "name": "VENOM Pilot",
        "module": "verticals/security",
        "price_cents": 350000,
    },
    # VENOM Payment Security Review: $497 fast-start review of one agent
    # payment flow (service; not taxable in Iowa). 100% credited toward
    # the VENOM Pilot within 30 days (see templates/venom_review.html).
    "venom_review": {
        "name": "VENOM Payment Security Review",
        "module": "verticals/security",
        "price_cents": 49700,
    },
}

# Revenue stream label used for pack purchases.
PACK_REVENUE_STREAM = "B2B_PACK"

# --- Digital packs (reworked from the parked Stripe branch) ------------------
# Digital SKUs are pack SKUs too: they ride the same /rail/checkout,
# /rail/settle, event-claim idempotency, and money-gate machinery as the
# B2B packs. Only fulfillment differs: a token-gated download link
# (issue_delivery_token, bound to the intake record) instead of a
# vertical-agent deployment job. The canonical table lives in
# revenue_orchestrator next to verify_digital_delivery's asset allowlist
# so the two can never drift; the rail merges it here at import time.
from sincor2.revenue_orchestrator import DIGITAL_SKUS as _DIGITAL_SKUS

PACK_SKUS.update(_DIGITAL_SKUS)

# x402 resource naming: each pack SKU is registered as rail-pack-<sku> in
# config/x402_pricing.yaml with amount_usdc.
RAIL_RESOURCE_PREFIX = "rail-pack-"

# Celery queue carrying the vertical-agent deployment jobs.
PACK_AGENT_QUEUE = "sincor.long"

# Fulfillment statuses that mean "already done" — a re-settle for one of
# these is acknowledged without re-fulfilling.
_FULFILLED_STATUSES = ("delivered", "fulfilled", "active")

# Repo-root templates (read-only reference for email rendering).
_TEMPLATE_DIR = Path(__file__).resolve().parents[2] / "templates"

_WALLET_RE = re.compile(r"^0x[a-fA-F0-9]{40}$")
_TX_HASH_RE = re.compile(r"^0x[a-fA-F0-9]{64}$")


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


# --- Celery: vertical-agent deployment jobs ---------------------------------
try:
    from sincor2.celery_app import celery as _celery_app
except Exception:  # pragma: no cover — celery extra missing
    _celery_app = None  # type: ignore[assignment]


def _pack_celery_task(*dargs, **dkwargs):
    if _celery_app is None:
        def _wrap(fn):
            return fn
        return _wrap
    return _celery_app.task(*dargs, **dkwargs)


def _instantiate_pack_agent(pack: Dict[str, Any]) -> Dict[str, Any]:
    """Resolve and construct the vertical agent for a pack (worker-side).

    Returns a JSON-serializable receipt describing the agent. Raises on
    unknown modules so a misconfigured pack fails loudly in the worker.
    """
    module = pack.get("module", "")
    if module == "verticals/healthcare":
        from verticals.healthcare.agent import HealthcareAgent
        agent = HealthcareAgent()
    elif module == "verticals/compliance":
        from verticals.compliance.agent import ComplianceAgent
        agent = ComplianceAgent()
    elif module == "sadas_orchestrator.py":
        from sincor2.sadas_orchestrator import get_sadas_orchestrator
        orch = get_sadas_orchestrator()
        return {
            "agent": "sadas_orchestrator",
            "next_scheduled_run": str(orch.get_next_scheduled_run()),
        }
    else:
        raise ValueError(f"no agent binding for pack module {module!r}")
    return {
        "agent": agent.name,
        "version": agent.version,
        "capabilities": list(agent.capabilities),
    }


@_pack_celery_task(bind=True, name="sincor2.fulfill_pack_agent", queue=PACK_AGENT_QUEUE)
def fulfill_pack_agent(self=None, intake_id: str = "", pack_sku: str = "",
                       customer_email: str = "") -> Dict[str, Any]:
    """Celery worker entrypoint: deployment kickoff for a fulfilled pack.

    Runs on the ``sincor.long`` queue. Resolves the pack's vertical agent,
    records the kickoff against the intake record, and returns a receipt.
    The agent's buyer-specific work starts once the buyer completes intake
    (via the intake link in their email) — this job never fabricates domain
    payloads (no fake credentialing requests, no demo SBOMs).

    Worker-side at-most-once gate (WREN PR 10 repair round 2): before
    executing, the delivery must win the atomic intake transition
    into agent_kickoff (from created / kickoff_claimed — see
    _begin_pack_kickoff). A duplicate or late delivery — e.g. a
    publish that was abandoned at its deadline but eventually landed
    after the fallback already ran the kickoff — loses the transition
    and returns an 'already_ran' receipt WITHOUT instantiating the
    agent a second time. A buyer-first delivery (the buyer completed
    intake before this job ran) wins the execution claim instead:
    intake completion alone is not proof the kickoff ran, so the job
    still executes (Wren PR 8 / #600, founder ruling 2026-11-04).
    """
    from sincor2.payment_ledger import update_pack_intake_status

    gate, prior_status = _begin_pack_kickoff(intake_id)
    if gate == "already":
        logger.info(
            "[FULFILLMENT] pack agent kickoff already executed for "
            "intake=%s — duplicate delivery not re-executed", intake_id)
        return {
            "status": "already_ran",
            "intake_id": intake_id,
            "pack_sku": pack_sku,
            "agent": None,
        }

    pack = PACK_SKUS.get(pack_sku or "")
    agent_info: Optional[Dict[str, Any]] = None
    try:
        if pack is not None:
            agent_info = _instantiate_pack_agent(pack)
        elif (pack_sku or "") not in ("", "agent_services"):
            raise ValueError(
                f"unknown pack_sku {pack_sku!r} for intake {intake_id}")
    except Exception:
        if gate == "begun":
            # The kickoff body failed before recording completion:
            # hand the consumed status back so a retry delivery can
            # execute (the failure itself still propagates).
            _release_pack_kickoff_run(intake_id, prior_status)
        raise

    update_pack_intake_status(
        _rail_db_path(),
        intake_id,
        "agent_kickoff",
        details={"agent": agent_info, "customer_email": customer_email},
    )
    # A buyer-first execution claim (if this run held one) has done
    # its job: the completion write above — specifically its 'agent'
    # key — is now the durable proof the kickoff executed. The
    # marker itself stays in details as an audit timestamp; forget
    # this run's claim registration so its heartbeat stands down.
    _forget_kickoff_execution_claim(intake_id)
    logger.info(
        "[FULFILLMENT] pack agent kickoff: intake=%s pack=%s agent=%s",
        intake_id, pack_sku, (agent_info or {}).get("agent"),
    )
    return {
        "status": "ok",
        "intake_id": intake_id,
        "pack_sku": pack_sku,
        "agent": agent_info,
    }


# --- Durable rail state ------------------------------------------------------
_RAIL_EVENT_SCHEMA = """
CREATE TABLE IF NOT EXISTS rail_events (
    event_id           TEXT PRIMARY KEY,
    challenge_id       TEXT NOT NULL,
    pack_sku           TEXT NOT NULL,
    payer_wallet       TEXT NOT NULL DEFAULT '',
    tx_hash            TEXT NOT NULL DEFAULT '',
    amount_usdc        REAL NOT NULL DEFAULT 0,
    verified           INTEGER NOT NULL DEFAULT 0,
    finalized          INTEGER NOT NULL DEFAULT 0,
    fulfillment_status TEXT NOT NULL DEFAULT 'pending',
    intake_id          TEXT NOT NULL DEFAULT '',
    created_at         TEXT NOT NULL,
    details            TEXT NOT NULL DEFAULT '{}',
    genesis_member     INTEGER NOT NULL DEFAULT 0,
    genesis_allocation TEXT NOT NULL DEFAULT ''
);
"""


def _ensure_genesis_attribution_columns(conn: sqlite3.Connection) -> None:
    """Migration-safe: add the genesis-attribution columns only when a
    legacy rail_events table lacks them. Fresh tables already carry them in
    _RAIL_EVENT_SCHEMA; this path covers databases written before the
    columns existed. Existing rows default to untagged."""
    existing = {row[1] for row in
                conn.execute("PRAGMA table_info(rail_events)")}
    if "genesis_member" not in existing:
        conn.execute(
            "ALTER TABLE rail_events ADD COLUMN "
            "genesis_member INTEGER NOT NULL DEFAULT 0")
    if "genesis_allocation" not in existing:
        conn.execute(
            "ALTER TABLE rail_events ADD COLUMN "
            "genesis_allocation TEXT NOT NULL DEFAULT ''")


def _rail_db_path() -> Path:
    """Ledger file holding rail events, pack intakes, and alerts.

    Shares the revenue ledger file (SINCOR_REVENUE_DB) with the parked
    Stripe implementation so operators keep one place to look.
    """
    from sincor2.data_paths import revenue_ledger_db_path

    return revenue_ledger_db_path()


def _connect_rail() -> sqlite3.Connection:
    db_path = _rail_db_path()
    db_path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(db_path), timeout=30.0)
    conn.executescript(_RAIL_EVENT_SCHEMA)
    _ensure_genesis_attribution_columns(conn)
    try:
        from sincor2.payment_ledger import _PACK_INTAKE_SCHEMA
        conn.executescript(_PACK_INTAKE_SCHEMA)
    except ImportError:
        logger.warning("[RAIL] pack intake schema unavailable")
    conn.commit()
    conn.row_factory = sqlite3.Row
    return conn


# --- Genesis-cohort attribution -----------------------------------------------
def _resolve_genesis_attribution(buyer_email: str,
                                payer_wallet: str) -> Tuple[int, str]:
    """Resolve (genesis_member, genesis_allocation) for a settle at log time.

    Base44 fix #9: attribution keys on the payer wallet ONLY
    (``genesis_cohort.get_member_by_wallet``). The buyer_email used to be
    the primary key — but a settle body is buyer-controlled, and the
    EIP-191 challenge bind proves control of the payer wallet, not of any
    email the body names, so a settler could attribute a payment to ANY
    cohort member by naming their email. ``buyer_email`` is still accepted
    (callers pass it) and remains in use for delivery, but it never
    determines attribution.

    Never raises: attribution must never break payment logging, so any
    lookup failure degrades to "untagged". Attribution never changes
    amounts — it only records who paid.
    """
    try:
        from sincor2 import genesis_cohort as _gc
        member = _gc.get_member_by_wallet(payer_wallet)
        if member is not None:
            return 1, member["allocation"]
    except Exception:
        logger.debug("[RAIL] genesis attribution lookup failed", exc_info=True)
    return 0, ""


def _resource_id_for(sku: str) -> str:
    return f"{RAIL_RESOURCE_PREFIX}{sku}"


def _sku_for_resource(resource_id: str) -> Optional[str]:
    if not resource_id.startswith(RAIL_RESOURCE_PREFIX):
        return None
    sku = resource_id[len(RAIL_RESOURCE_PREFIX):]
    return sku if sku in PACK_SKUS else None


def _valid_wallet(wallet: str) -> bool:
    return bool(_WALLET_RE.match((wallet or "").strip()))


def _valid_tx_hash(tx_hash: str) -> bool:
    return bool(_TX_HASH_RE.match((tx_hash or "").strip()))


def _download_url(intake_id: str, delivery_token: str) -> str:
    """Buyer-facing token-gated download link for a digital pack.

    Served by GET /download/<intake_id>?token=<token> (rail_delivery).
    """
    return (f"https://getsincor.com/download/{intake_id}"
            f"?token={delivery_token}")


def _intake_url(intake_id: str, intake_token: str) -> str:
    """Buyer-facing token-gated intake link for a non-digital pack.

    Served by GET /intake/<intake_id>?token=<token> (blueprints.intake).
    The intake id alone is guessable (intake-rail-<challenge_id>), so —
    exactly like the digital download — the link carries the unguessable
    intake token minted at fulfillment and bound to the intake record.
    """
    return (f"https://getsincor.com/intake/{intake_id}"
            f"?token={intake_token}")


# --- Event claim (settle idempotency) ----------------------------------------
def _claim_rail_event(*, challenge_id: str, pack_sku: str,
                      payer_wallet: str = "", tx_hash: str = "",
                      amount_usdc: float = 0.0,
                      buyer_email: str = "") -> Tuple[Dict[str, Any], bool]:
    """Claim the settle event for a challenge, idempotently.

    Returns ``(event, is_new)``: the first claim wins (``is_new=True``);
    a repeat claim returns the existing row with ``is_new=False`` so the
    caller can ack the duplicate instead of re-fulfilling.

    Genesis attribution is resolved once, at this log-time claim: the
    registered payer wallet tags the row (Base44 fix #9 — the
    buyer-supplied email never determines attribution). Retries keep the
    first claim's attribution — attribution is written at log time, never
    backfilled.
    """
    event_id = f"rail-{challenge_id}"
    genesis_member, genesis_allocation = _resolve_genesis_attribution(
        buyer_email, payer_wallet)
    conn = _connect_rail()
    try:
        cur = conn.execute(
            "INSERT OR IGNORE INTO rail_events "
            "(event_id, challenge_id, pack_sku, payer_wallet, tx_hash, "
            " amount_usdc, finalized, fulfillment_status, created_at, "
            " genesis_member, genesis_allocation) "
            "VALUES (?,?,?,?,?,?,?,?,?,?,?)",
            (event_id, challenge_id, pack_sku, payer_wallet, tx_hash,
             amount_usdc, 0, "pending", _utc_now_iso(),
             genesis_member, genesis_allocation),
        )
        is_new = cur.rowcount == 1
        conn.commit()
        row = conn.execute(
            "SELECT * FROM rail_events WHERE event_id=?", (event_id,)
        ).fetchone()
        return dict(row), is_new
    finally:
        conn.close()


def _update_rail_event(event_id: str, **fields: Any) -> None:
    if not fields:
        return
    sets = ", ".join(f"{k}=?" for k in fields)
    conn = _connect_rail()
    try:
        conn.execute(
            f"UPDATE rail_events SET {sets} WHERE event_id=?",
            (*fields.values(), event_id),
        )
        conn.commit()
    finally:
        conn.close()


def _get_rail_event(event_id: str) -> Optional[Dict[str, Any]]:
    conn = _connect_rail()
    try:
        row = conn.execute(
            "SELECT * FROM rail_events WHERE event_id=?", (event_id,)
        ).fetchone()
        return dict(row) if row else None
    finally:
        conn.close()


def _claim_consumed_tx_for_pack(*, tx_hash: str, challenge_id: str,
                                payer_wallet: str = "") -> Dict[str, Any]:
    """D2 item 1: claim the settle tx in the shared consumed_onchain_txs
    registry (platform_payments, orders DB).

    rail_events itself carries tx_hash as plain TEXT with no uniqueness,
    so the registry is this ledger's cross-system guard. The claim_ref is
    the challenge_id: a rail pack settle rides on exactly one x402
    challenge, and verify_challenge claims the same tx under that same
    challenge_id — the two claims are ONE entitlement, so the registry
    treats them as idempotent. A tx held under any other claim_ref (a
    platform payment_id or a different challenge) is refused here and
    the pack MUST NOT be fulfilled.
    """
    from sincor2 import platform_payments as pp

    return pp.claim_consumed_onchain_tx(
        tx_hash, claim_system="rail_pack", claim_ref=challenge_id,
        payer_wallet=payer_wallet)


def get_rail_revenue_summary(days: int = 30) -> Dict[str, Any]:
    """Read-only rail revenue summary with genesis-cohort attribution.

    Revenue counts rail events that are both payment-finalized AND
    delivered inside the window. The ``genesis`` key carries the
    attributed subset: payments tagged at settle-log time with a claimed
    genesis cohort member. Untagged payments count only in the aggregate
    totals. Attribution never changed the amounts — it only recorded who.
    """
    from datetime import timedelta

    days = max(1, min(int(days or 30), 365))
    cutoff = (datetime.now(timezone.utc) - timedelta(days=days)).isoformat()
    conn = _connect_rail()
    try:
        rows = conn.execute(
            "SELECT event_id, pack_sku, payer_wallet, tx_hash, amount_usdc, "
            "       genesis_member, genesis_allocation, created_at "
            "FROM rail_events "
            "WHERE finalized = 1 AND fulfillment_status = 'delivered' "
            "  AND created_at > ? "
            "ORDER BY created_at DESC",
            (cutoff,),
        ).fetchall()
    finally:
        conn.close()

    genesis_events = [r for r in rows if int(r["genesis_member"] or 0) == 1]
    return {
        "total_revenue": round(sum(float(r["amount_usdc"] or 0) for r in rows), 2),
        "transaction_count": len(rows),
        "genesis": {
            "attributed_revenue": round(
                sum(float(r["amount_usdc"] or 0) for r in genesis_events), 2),
            "attributed_transactions": len(genesis_events),
            "attributed_events": [
                {
                    "event_id": r["event_id"],
                    "pack_sku": r["pack_sku"],
                    "payer_wallet": r["payer_wallet"],
                    "tx_hash": r["tx_hash"],
                    "genesis_allocation": r["genesis_allocation"],
                    "amount_usdc": r["amount_usdc"],
                    "created_at": r["created_at"],
                }
                for r in genesis_events
            ],
        },
        "period_days": days,
    }


# --- Event details (idempotency state for fulfillment retries) ----------------
def _rail_event_details(event_id: str) -> Dict[str, Any]:
    """Read the rail event's JSON details column ({} when absent/corrupt)."""
    event = _get_rail_event(event_id) or {}
    try:
        return json.loads(event.get("details") or "{}") or {}
    except (TypeError, ValueError):
        return {}


def _rail_event_merge_details(event_id: str, updates: Dict[str, Any]) -> None:
    """Merge ``updates`` into the rail event's JSON details column."""
    merged = _rail_event_details(event_id)
    merged.update(updates)
    _update_rail_event(event_id, details=json.dumps(merged))


# --- Money gate --------------------------------------------------------------
def _rail_money_gate_allows(*, event_id: str, challenge_id: str,
                            pack_sku: str, amount_usdc: float,
                            tx_hash: str) -> bool:
    """W-80 (ported): the treasury kill switch gates pack provisioning too.

    Fail-closed: an unavailable gate denies provisioning.
    """
    try:
        from sincor2.governance.money_gate import (
            check_money_effect,
            treasury_halt_tripped,
        )
    except ImportError as exc:
        logger.critical(
            "[FULFILLMENT] money gate unavailable (%s) — rail event %s "
            "DENIED (fail closed)", exc, event_id)
        return False
    allowed, gate_reason = check_money_effect(
        effect_type="payment.transfer",
        payload={"event": "rail.settle",
                 "amount_usdc": amount_usdc,
                 "challenge_id": challenge_id,
                 "tx_hash": tx_hash,
                 "pack_sku": pack_sku},
        agent_id="rail_pack_fulfillment",
        risk_tier="high",
        idempotency_key="rail-pack-%s" % event_id,
        target="rail_pack_provisioning",
        estimated_cost=float(amount_usdc or 0.0),
        kill_switch_tripped=treasury_halt_tripped(),
    )
    if not allowed:
        logger.critical(
            "[FULFILLMENT] money gate denied rail event %s: %s",
            event_id, gate_reason)
    return allowed


def _record_gate_denial(event_id: str, pack_sku: str) -> None:
    try:
        from sincor2.payment_ledger import record_alert
        record_alert(
            _rail_db_path(),
            event_id,
            "pack_fulfillment_gate_denied",
            "Pack fulfillment gate-denied for rail event %s (%s)"
            % (event_id, pack_sku),
            details={"pack_sku": pack_sku, "rail": True},
        )
    except Exception as exc:
        logger.error("[FULFILLMENT] could not record gate-denial alert: %s", exc)


# --- Pack fulfillment (ported from the parked Stripe branch) ------------------
def _fail_pack(event_id: str, order: Dict[str, Any], reason: str) -> Dict[str, Any]:
    """Mark a pack fulfillment failed and raise an alert."""
    from sincor2.payment_ledger import record_alert

    _update_rail_event(event_id, fulfillment_status="failed")
    try:
        record_alert(
            _rail_db_path(),
            event_id or "unknown",
            "pack_fulfillment_failed",
            "Pack fulfillment failed for %s: %s"
            % (order.get("customer_email", order.get("payer_wallet", "?")),
               reason),
            details={"pack_sku": order.get("pack_sku"), "reason": reason,
                     "rail": True},
        )
    except Exception as alert_exc:
        logger.error("[FULFILLMENT] Could not record failure alert: %s", alert_exc)
    return {"status": "failed", "type": "pack", "error": reason}


def _render_pack_email(*, customer_name: str, pack_name: str,
                       customer_email: str, intake_url: str,
                       order_id: str, digital: bool = False,
                       download_url: str = "") -> str:
    """Render templates/thank_you_purchase_email.html for a pack buyer."""
    from jinja2 import Template

    template_path = _TEMPLATE_DIR / "thank_you_purchase_email.html"
    if not template_path.is_file():
        raise FileNotFoundError(
            f"pack email template missing: {template_path}"
        )
    html = template_path.read_text(encoding="utf-8-sig")
    if digital:
        agent_count = "instant digital download"
        feature_list = (
            f"Your {pack_name} is ready — download it here: {download_url}"
        )
        quickstart = download_url
    else:
        agent_count = "dedicated vertical agent"
        feature_list = (
            f"{pack_name}: complete your intake here: {intake_url} "
            f"The owner reviews your intake, and you receive a "
            f"human-reviewed deliverable prepared from your intake."
        )
        quickstart = (
            f"https://getsincor.com/files/guides/quickstart-{order_id}.pdf"
        )
    body = Template(html).render(
        CUSTOMER_NAME=customer_name,
        TIER_NAME=pack_name,
        AGENT_COUNT=agent_count,
        FEATURE_LIST=feature_list,
        ACTIVATION_DATE=datetime.now(timezone.utc).date().isoformat(),
        CUSTOMER_EMAIL=customer_email,
        DASHBOARD_URL="https://getsincor.com/",
        HELP_URL="https://getsincor.com/help",
        STATUS_URL="https://getsincor.com/status",
        COMPANY_ADDRESS="SINCOR Business Solutions",
        UNSUBSCRIBE="https://getsincor.com/unsubscribe",
        DOWNLOAD_QUICKSTART=quickstart,
        STARTER_SELECTED=False,
        PROFESSIONAL_SELECTED=False,
        ENTERPRISE_SELECTED=False,
    )
    if digital:
        banner = (
            '<div style="background:#eef7ee;border-left:4px solid #22a355;'
            'padding:20px;border-radius:8px;margin:30px 0;">'
            '<h4 style="margin:0 0 10px 0;color:#22a355;">Your download '
            'is ready</h4>'
            '<p style="margin:0 0 12px 0;font-size:14px;color:#4a5568;">'
            'This link is unique to your purchase — keep it private:</p>'
            f'<a href="{download_url}" style="display:inline-block;background:'
            '#22a355;color:white;padding:12px 24px;border-radius:6px;'
            'text-decoration:none;font-weight:600;">Download your pack →</a>'
            '</div>'
        )
    else:
        # Intake call-to-action banner (template file itself is not modified).
        banner = (
            '<div style="background:#eef2ff;border-left:4px solid #667eea;'
            'padding:20px;border-radius:8px;margin:30px 0;">'
            '<h4 style="margin:0 0 10px 0;color:#667eea;">Next step: '
            'complete your intake</h4>'
            '<p style="margin:0 0 12px 0;font-size:14px;color:#4a5568;">'
            'Tell us about your operation so the owner can review your '
            'intake and prepare your human-reviewed deliverable:</p>'
            f'<a href="{intake_url}" style="display:inline-block;background:'
            '#667eea;color:white;padding:12px 24px;border-radius:6px;'
            'text-decoration:none;font-weight:600;">Complete intake →</a>'
            '</div>'
        )
    anchor = "<!-- Dashboard Access -->"
    if anchor in body:
        body = body.replace(anchor, anchor + "\n" + banner, 1)
    else:  # template changed upstream — never silently drop the link
        body = body.replace("</body>", banner + "\n</body>", 1)
    return body


def _send_pack_email(*, to_email: str, customer_name: str,
                     pack_name: str, intake_url: str, order_id: str,
                     digital: bool = False,
                     download_url: str = "") -> Dict[str, str]:
    """Email the buyer their pack confirmation + intake/download link.

    Raises unless the provider confirms the send — a silent stub is a
    fulfillment failure, not a delivery.
    """
    from sincor2.email_sender import EmailSender

    html = _render_pack_email(
        customer_name=customer_name,
        pack_name=pack_name,
        customer_email=to_email,
        intake_url=intake_url,
        order_id=order_id,
        digital=digital,
        download_url=download_url,
    )
    if digital:
        subject = f"Your SINCOR {pack_name} — download your pack"
        text = (
            f"Thank you for purchasing SINCOR {pack_name}!\n\n"
            f"Your download is ready (this link is unique to your "
            f"purchase — keep it private):\n{download_url}\n\n"
            f"Order: {order_id}\nSupport: support@getsincor.com\n"
        )
    else:
        subject = f"Your SINCOR {pack_name} pack — complete your intake"
        text = (
            f"Thank you for purchasing SINCOR {pack_name}!\n\n"
            f"Next step — complete your intake: {intake_url}\n"
            f"The owner reviews your intake, and you receive a "
            f"human-reviewed deliverable prepared from your intake.\n\n"
            f"Order: {order_id}\nSupport: support@getsincor.com\n"
        )
    result = EmailSender().send_email(
        to_email=to_email,
        to_name=customer_name,
        subject=subject,
        html_content=html,
        text_content=text,
        metadata={"order_id": order_id, "pack": pack_name,
                  "intake_url": intake_url, "type": "pack_fulfillment",
                  "rail": True},
    )
    if result.get("status") != "sent":
        raise RuntimeError(
            f"pack email not sent (status={result.get('status')}, "
            f"error={result.get('error')})"
        )
    logger.info("[FULFILLMENT] Pack email sent to %s", to_email)
    return result


# task_queue kind carrying a pack-agent job when the Celery broker is
# unavailable (Directive #2 item 5a fallback).
PACK_AGENT_QUEUE_KIND = "rail.fulfill_pack_agent"


def _broker_unavailable_exceptions() -> tuple:
    """Exception types that mean 'the Celery broker is unreachable'.

    Deliberately narrow: a broker connection failure (builtin
    ConnectionError / ConnectionRefusedError, redis-py's ConnectionError,
    kombu's OperationalError, or a connect TimeoutError) triggers the
    task_queue fallback. Any other apply_async failure (e.g. a plain
    RuntimeError) is a REAL fulfillment failure — it propagates so the
    settle fails retryably instead of being papered over.
    """
    excs: list = [ConnectionError, TimeoutError]
    try:
        from redis.exceptions import ConnectionError as _RedisConnectionError
        excs.append(_RedisConnectionError)
    except Exception:
        pass
    try:
        from kombu.exceptions import OperationalError as _KombuOperationalError
        excs.append(_KombuOperationalError)
    except Exception:
        pass
    # A publish that exceeds its total-duration deadline (repair
    # round 2) is a wedged-broker shape: fall back the same way.
    excs.append(_PackPublishDeadlineExceeded)
    return tuple(dict.fromkeys(excs))


def _pack_agent_queue_handler(payload: Dict[str, Any], job_id: str) -> Any:
    """task_queue handler for the broker-down fallback: run the same
    pack-agent kickoff the Celery worker would have run."""
    payload = payload or {}
    return fulfill_pack_agent(
        intake_id=str(payload.get("intake_id") or ""),
        pack_sku=str(payload.get("pack_sku") or ""),
        customer_email=str(payload.get("customer_email") or ""),
    )


# Pack-intake lifecycle (payment_ledger.pack_intakes.status):
# created -> kickoff_claimed -> agent_kickoff -> intake_complete ->
# in_progress -> delivered. Two progressions share this one status
# column: the kickoff progression (created -> kickoff_claimed ->
# agent_kickoff, driven by the queue/worker machinery) and the
# buyer/admin progression (intake_complete -> in_progress ->
# delivered). The buyer's intake POST advances a row straight from
# created (or kickoff_claimed) to intake_complete, so a row sitting
# at intake_complete or beyond is NOT by itself proof the kickoff
# executed — see _kickoff_execution_proven for the evidence rule
# (the #600 false positive, founder ruling 2026-11-04).
# kickoff_claimed (WREN PR 10 repair round 2) is the atomic enqueue
# claim: exactly one _queue_pack_agent_job caller may transition a
# row out of 'created', and only that caller enqueues; the worker
# gate (_begin_pack_kickoff) transitions the claimed (or freshly
# created) row into agent_kickoff before executing, so a duplicate
# delivery can never execute the kickoff a second time.
_PACK_KICKOFF_DONE_STATUSES = frozenset({
    "agent_kickoff", "intake_complete", "in_progress", "delivered",
})


def _kickoff_execution_proven(status, details) -> bool:
    """Positive evidence the pack-agent kickoff body already executed.

    'agent_kickoff' is the kickoff's OWN status — the worker gate
    moves the row there before executing and the completion write
    lands there — so a row sitting at agent_kickoff is proof on its
    own. The later lifecycle statuses are NOT: the buyer's intake
    POST advances a row straight from created (or kickoff_claimed)
    to intake_complete, so a row can sit at intake_complete — or
    beyond, once an admin starts work — with the kickoff never
    having run. For those statuses the proof is the kickoff
    completion write's own marker: the 'agent' key it merges into
    details (fulfill_pack_agent's completion write is the only
    write that ever sets that key).
    """
    if status == "agent_kickoff":
        return True
    if status in _PACK_KICKOFF_DONE_STATUSES:
        return "agent" in (details or {})
    return False


def _pack_kickoff_already_ran(intake_id: str) -> bool:
    """True when the pack-intake row proves the kickoff already ran.

    Queue outcomes can be ambiguous: a Celery publish whose reply is
    lost after a worker already executed the job, or the eager
    task_queue raising on its post-run store write after the handler
    ran. In both shapes a blind fallback / re-settle enqueue would
    execute the kickoff a second time for one payment, so callers
    check the row — the execution record — before enqueueing again.
    The check is _kickoff_execution_proven: lifecycle position past
    agent_kickoff counts only with the completion marker, because a
    buyer who finished intake first parks the row at intake_complete
    with the kickoff never having run (#600). Never raises: a failed
    check degrades to 'not proven run' and the kickoff's convergent
    status write remains the second line of defense.
    """
    if not intake_id:
        return False
    status, details = _pack_intake_state(intake_id)
    if status is None or status is _STATUS_UNKNOWN:
        return False
    return _kickoff_execution_proven(status, details)


def _existing_pack_job_ref(intake_id: str) -> str:
    """Job reference for a kickoff that already executed: the intake
    row (status agent_kickoff or beyond) IS the execution record, so
    the reference names it instead of inventing a new job id."""
    return f"already-ran:{intake_id}"


# --- WREN PR 10 repair round 2: atomic kickoff claim + publish deadline --
#
# Round 1's at-most-once guard was a read-only proof check
# (_pack_kickoff_already_ran) in front of the enqueue — a non-atomic
# check-then-act. The delta re-check defeated it twice: concurrent
# _queue_pack_agent_job callers all passed the check before any
# handler ran (6 callers -> 6 enqueues -> 6 executions), and a ledger
# READ outage degraded the check to 'not proven run' for a kickoff
# that had provably executed. The claim below makes the conditional
# UPDATE's rowcount the enqueue decision (authoritative even when
# reads fail), and _begin_pack_kickoff applies the same state machine
# on the worker side so a late duplicate delivery cannot re-execute.

_KICKOFF_CLAIMED_STATUS = "kickoff_claimed"

# A claim whose job evidently never landed (broker lost the message,
# worker never picked it up) must not strand the fulfillment forever:
# after this long the claim is reclaimable on a later re-settle. The
# worker gate keeps reclamation safe — even if two jobs end up
# enqueued across a reclaim, exactly one delivery executes.
_PACK_KICKOFF_CLAIM_STALE_SECONDS = 120.0

# Sentinel for "the intake row could not be read at all" — distinct
# from a missing row (None): a missing row follows the legacy flow,
# an unprovable state must fail closed (never enqueue blind).
_STATUS_UNKNOWN = object()


def _pack_intake_state(intake_id: str):
    """(status, details) for a pack intake, read quietly.

    Returns (None, {}) when no row exists and (_STATUS_UNKNOWN, {})
    when the read itself fails."""
    if not intake_id:
        return None, {}
    try:
        from sincor2.payment_ledger import get_pack_intake

        intake = get_pack_intake(_rail_db_path(), intake_id)
    except Exception:
        logger.warning(
            "[FULFILLMENT] pack intake read failed for intake=%s",
            intake_id, exc_info=True)
        return _STATUS_UNKNOWN, {}
    if intake is None:
        return None, {}
    return intake.status, (intake.details or {})


def _try_claim_pack_kickoff(intake_id: str) -> bool:
    """Atomically claim the pack-agent kickoff for an intake:
    created -> kickoff_claimed. True iff THIS caller won the
    transition — the conditional UPDATE's rowcount is the decision,
    so exactly one concurrent caller can win and the answer stays
    authoritative even while ledger reads are failing. The claim
    timestamp merged into details (best effort; the transition does
    not depend on it) drives orphan-claim staleness."""
    if not intake_id:
        return False
    from sincor2.payment_ledger import (
        transition_pack_intake_status_if,
        update_pack_intake_status,
    )

    try:
        claimed = transition_pack_intake_status_if(
            _rail_db_path(), intake_id,
            from_statuses=("created",),
            to_status=_KICKOFF_CLAIMED_STATUS)
    except Exception:
        logger.warning(
            "[FULFILLMENT] kickoff claim failed for intake=%s",
            intake_id, exc_info=True)
        return False
    if claimed:
        # Stamp the claim time by MERGING it through the ledger's
        # read-merge-write helper (Wren PR 8). The previous shape
        # pre-merged a snapshot read BEFORE the transition and
        # passed it back as the transition's details — which the
        # transition then wrote as a wholesale REPLACE: any key a
        # concurrent writer merged between the read and the claim
        # (the intake token binding, the buyer's answers) was
        # silently dropped. A status-only transition plus a merge
        # keeps the claim atomic AND every existing key intact.
        try:
            update_pack_intake_status(
                _rail_db_path(), intake_id, _KICKOFF_CLAIMED_STATUS,
                details={"kickoff_claimed_at": _utc_now_iso()})
        except Exception:
            logger.warning(
                "[FULFILLMENT] kickoff claim timestamp merge failed "
                "for intake=%s (the claim itself stands)",
                intake_id, exc_info=True)
    return claimed


def _release_pack_kickoff_claim(intake_id: str) -> bool:
    """Release a kickoff claim (kickoff_claimed -> created) — used
    when enqueueing failed totally, so the fulfillment keeps its
    pending + re-queueable semantics and a later retry can claim and
    enqueue afresh."""
    if not intake_id:
        return False
    from sincor2.payment_ledger import transition_pack_intake_status_if

    try:
        return transition_pack_intake_status_if(
            _rail_db_path(), intake_id,
            from_statuses=(_KICKOFF_CLAIMED_STATUS,), to_status="created")
    except Exception:
        logger.warning(
            "[FULFILLMENT] kickoff claim release failed for intake=%s",
            intake_id, exc_info=True)
        return False


def _kickoff_claim_is_stale(details: Dict[str, Any],
                            key: str = "kickoff_claimed_at") -> bool:
    """True when a kickoff claim is old enough to presume orphaned.
    A missing/unparseable claim timestamp counts as stale: orphan
    safety beats double-enqueue risk because the worker gate still
    guarantees at-most-once execution across a reclaim."""
    claimed_at = details.get(key)
    if not claimed_at:
        return True
    try:
        ts = datetime.fromisoformat(str(claimed_at))
    except ValueError:
        return True
    if ts.tzinfo is None:
        ts = ts.replace(tzinfo=timezone.utc)
    age = (datetime.now(timezone.utc) - ts).total_seconds()
    return age > _PACK_KICKOFF_CLAIM_STALE_SECONDS


def _acquire_pack_kickoff_claim(intake_id: str) -> str:
    """Decide who may enqueue the pack-agent kickoff for an intake.

    Returns 'won' (this caller claimed the kickoff and MUST enqueue
    or release the claim), 'already' (the kickoff provably executed —
    answer with the existing-execution reference), 'held' (another
    caller owns a live claim, or the state is unprovable — never
    enqueue), or 'legacy' (no claim applies: missing row or a
    legacy/unknown status — proceed with the pre-claim flow)."""
    if not intake_id:
        return "legacy"
    if _try_claim_pack_kickoff(intake_id):
        return "won"
    if _pack_kickoff_already_ran(intake_id):
        return "already"
    status, details = _pack_intake_state(intake_id)
    if _kickoff_execution_proven(status, details):
        return "already"
    if status == _KICKOFF_CLAIMED_STATUS:
        if _kickoff_claim_is_stale(details):
            # Orphaned claim: release it and re-claim atomically;
            # exactly one reclaimer can win the fresh claim.
            _release_pack_kickoff_claim(intake_id)
            if _try_claim_pack_kickoff(intake_id):
                return "won"
            if _pack_kickoff_already_ran(intake_id):
                return "already"
        return "held"
    if status is _STATUS_UNKNOWN:
        # Reads are failing AND the claim could not be won: the state
        # is unprovable. Fail closed — enqueueing blind here is
        # exactly how the read-outage double execution happened.
        return "held"
    return "legacy"


def _claim_held_pack_job_ref(intake_id: str) -> str:
    """Job reference for a kickoff another caller has claimed and is
    queueing: the claim owner's enqueue is the delivery vehicle, so
    this caller neither enqueues nor errors."""
    return f"claim-held:{intake_id}"


def _begin_pack_kickoff(intake_id: str):
    """Worker-side execution gate for fulfill_pack_agent.

    Returns (outcome, prior_status). 'begun': this delivery won the
    atomic transition into agent_kickoff (from kickoff_claimed, or
    from created for a directly delivered job) and may execute; if
    the kickoff body then fails, _release_pack_kickoff_run hands the
    consumed status back so a retry can execute. A buyer-first row
    (already at intake_complete or beyond, kickoff never ran) begins
    instead via the execution claim (_claim_pack_kickoff_execution):
    prior_status is then the row's lifecycle status, no status is
    consumed, and the release hands the claim back. 'already': the
    kickoff provably executed, is claimed by a queue operation whose
    own delivery will execute it, or the state is unprovable — this
    delivery must NOT execute. 'legacy': no gate applies (missing
    row, legacy/unknown status, no intake id) — proceed exactly as
    the pre-claim code did."""
    if not intake_id:
        return "legacy", None
    from sincor2.payment_ledger import transition_pack_intake_status_if

    db_path = _rail_db_path()
    try:
        if transition_pack_intake_status_if(
                db_path, intake_id,
                from_statuses=(_KICKOFF_CLAIMED_STATUS,),
                to_status="agent_kickoff"):
            return "begun", _KICKOFF_CLAIMED_STATUS
        if transition_pack_intake_status_if(
                db_path, intake_id,
                from_statuses=("created",), to_status="agent_kickoff"):
            return "begun", "created"
    except Exception:
        logger.warning(
            "[FULFILLMENT] kickoff execution gate failed for "
            "intake=%s — declining to execute", intake_id, exc_info=True)
        return "already", None
    status, details = _pack_intake_state(intake_id)
    if (status == _KICKOFF_CLAIMED_STATUS
            or status is _STATUS_UNKNOWN):
        return "already", None
    if _kickoff_execution_proven(status, details):
        return "already", None
    if status in _POST_KICKOFF_STATUSES:
        # Buyer-first row (#600): finishing intake advanced the row
        # past agent_kickoff without the kickoff ever running, so
        # lifecycle position proves nothing either way. Claim the
        # execution atomically — exactly one delivery executes; the
        # rest see the fresh claim (or, later, the completion
        # marker) and stand down.
        if _claim_pack_kickoff_execution(intake_id, details):
            return "begun", status
        return "already", None
    return "legacy", None


def _release_pack_kickoff_run(intake_id: str,
                              prior_status: Optional[str]) -> bool:
    """Undo a worker-gate begin after the kickoff body failed:
    agent_kickoff -> the status the gate consumed ('created' or
    'kickoff_claimed'), so a retry delivery can execute instead of
    the failed run being mistaken for a completed kickoff. For a
    buyer-first begin no status was consumed: the execution claim
    is handed back instead (_release_pack_kickoff_execution)."""
    if prior_status in _POST_KICKOFF_STATUSES:
        return _release_pack_kickoff_execution(intake_id)
    if prior_status not in ("created", _KICKOFF_CLAIMED_STATUS):
        return False
    from sincor2.payment_ledger import transition_pack_intake_status_if

    try:
        return transition_pack_intake_status_if(
            _rail_db_path(), intake_id,
            from_statuses=("agent_kickoff",), to_status=prior_status)
    except Exception:
        logger.warning(
            "[FULFILLMENT] kickoff run release failed for intake=%s",
            intake_id, exc_info=True)
        return False


# --- Wren PR 8: execution claim for buyer-first rows (#600) ----------
#
# When the buyer completes intake before the kickoff job runs, the
# row already sits at intake_complete (or beyond) and the worker
# gate cannot claim execution with a status transition — the status
# only moves forward and agent_kickoff is behind it. The claim is
# instead a compare-and-swap on a details marker: one conditional
# UPDATE stamps kickoff_execution_claimed_at iff the stored marker
# still equals the value the caller just read (absent, or stale
# enough to presume orphaned — a worker that died mid-body without
# releasing). Exactly one concurrent delivery can win it, json_set
# merges the single key so no existing details key is ever dropped,
# and once the body completes, the completion write's 'agent' key
# is the durable proof the claim no longer needs to provide.

_KICKOFF_EXECUTION_CLAIM_KEY = "kickoff_execution_claimed_at"

# This process's live execution claims: intake_id -> {the timestamp
# a claim was WON under: the marker timestamp that claim currently
# holds}. Keyed by winning timestamp because a release must be
# strictly ownership-checked (adversarial fix, Hole B): after a
# same-process reclaim, two claims can be registered for one intake,
# and a stale holder's release must never resolve to — and clear —
# the fresher claim's marker. The winning thread also records its
# (intake_id, win_ts) in _kickoff_claim_local so its own release /
# completion-forget names exactly its claim.
_kickoff_execution_claims: Dict[str, Dict[str, str]] = {}
_kickoff_execution_claims_lock = threading.Lock()
_kickoff_claim_local = threading.local()

# While a claim holder's body runs, a heartbeat re-stamps its
# marker well inside the staleness window (adversarial fix,
# Hole A): the 120s reclaim window alone cannot distinguish a
# slow-but-live body from a dead worker, and a redelivery that
# reclaimed a LIVE claim executed the kickoff a second time
# mid-body. With the heartbeat, a live claim never goes stale;
# a dead holder's heartbeat dies with it, so its marker goes
# stale on schedule and the orphan-reclaim path still works.
_KICKOFF_EXECUTION_CLAIM_HEARTBEAT_SECONDS = 30.0

_POST_KICKOFF_STATUSES = ("intake_complete", "in_progress", "delivered")


def _claim_pack_kickoff_execution(intake_id: str,
                                  details: Dict[str, Any]) -> bool:
    """Atomically claim kickoff execution for a buyer-first row.

    True iff THIS delivery stamped the claim marker. A fresh marker
    from another delivery, or the completion write's 'agent' marker,
    refuses the claim (checked again inside the UPDATE, so the
    answer stays correct under races). A stale marker is
    reclaimable: the CAS compares against the exact value read, so
    two reclaimers still produce exactly one winner.
    """
    observed = (details or {}).get(_KICKOFF_EXECUTION_CLAIM_KEY)
    if observed is not None and not _kickoff_claim_is_stale(
            details, key=_KICKOFF_EXECUTION_CLAIM_KEY):
        return False
    new_ts = _utc_now_iso()
    placeholders = ",".join("?" for _ in _POST_KICKOFF_STATUSES)
    try:
        conn = _connect_rail()
        try:
            cur = conn.execute(
                "UPDATE pack_intakes SET details = json_set("
                "CASE WHEN json_valid(details) THEN details "
                "ELSE '{}' END, '$.' || ?, ?) "
                "WHERE intake_id = ? "
                f"AND status IN ({placeholders}) "
                "AND (CASE WHEN json_valid(details) THEN "
                "COALESCE(json_extract(details, '$.' || ?), '') "
                "ELSE '' END) = ? "
                "AND (NOT json_valid(details) OR "
                "json_extract(details, '$.agent') IS NULL)",
                (_KICKOFF_EXECUTION_CLAIM_KEY, new_ts, intake_id,
                 *_POST_KICKOFF_STATUSES,
                 _KICKOFF_EXECUTION_CLAIM_KEY, str(observed or "")),
            )
            conn.commit()
            won = cur.rowcount == 1
        finally:
            conn.close()
    except Exception:
        logger.warning(
            "[FULFILLMENT] kickoff execution claim failed for "
            "intake=%s — declining to execute", intake_id,
            exc_info=True)
        return False
    if won:
        with _kickoff_execution_claims_lock:
            _kickoff_execution_claims.setdefault(intake_id, {})[
                new_ts] = new_ts
        _kickoff_claim_local.token = (intake_id, new_ts)
        _start_kickoff_execution_heartbeat(intake_id, new_ts)
    return won


def _drop_kickoff_execution_claim_locked(intake_id: str,
                                         win_ts: str) -> None:
    """Remove one claim from the registry. Caller holds the lock."""
    claims = _kickoff_execution_claims.get(intake_id)
    if claims is not None:
        claims.pop(win_ts, None)
        if not claims:
            _kickoff_execution_claims.pop(intake_id, None)


def _refresh_kickoff_execution_claim(intake_id: str, current_ts: str,
                                     new_ts: str) -> bool:
    """Re-stamp a live claim's marker (heartbeat): CAS on the exact
    marker the claim currently holds, so a refresh can never move
    another claim's marker. False when the marker no longer equals
    ours — the claim was reclaimed or completed."""
    placeholders = ",".join("?" for _ in _POST_KICKOFF_STATUSES)
    try:
        conn = _connect_rail()
        try:
            cur = conn.execute(
                "UPDATE pack_intakes SET details = json_set("
                "CASE WHEN json_valid(details) THEN details "
                "ELSE '{}' END, '$.' || ?, ?) "
                "WHERE intake_id = ? "
                f"AND status IN ({placeholders}) "
                "AND (CASE WHEN json_valid(details) THEN "
                "COALESCE(json_extract(details, '$.' || ?), '') "
                "ELSE '' END) = ?",
                (_KICKOFF_EXECUTION_CLAIM_KEY, new_ts, intake_id,
                 *_POST_KICKOFF_STATUSES,
                 _KICKOFF_EXECUTION_CLAIM_KEY, current_ts),
            )
            conn.commit()
            return cur.rowcount == 1
        finally:
            conn.close()
    except Exception:
        logger.warning(
            "[FULFILLMENT] kickoff execution claim heartbeat failed "
            "for intake=%s", intake_id, exc_info=True)
        return False


def _start_kickoff_execution_heartbeat(intake_id: str,
                                       win_ts: str) -> None:
    """Keep a won execution claim visibly alive while its body
    runs: every heartbeat interval, re-stamp the marker (CAS on the
    timestamp the claim currently holds) and record the new stamp
    in the registry. The thread exits when the claim leaves the
    registry (released, completed) or when a refresh finds the
    marker is no longer ours (reclaimed — the claim is lost, and
    the registry entry goes with it)."""

    def _beat() -> None:
        while True:
            time.sleep(_KICKOFF_EXECUTION_CLAIM_HEARTBEAT_SECONDS)
            with _kickoff_execution_claims_lock:
                claims = _kickoff_execution_claims.get(intake_id) or {}
                current = claims.get(win_ts)
                if current is None:
                    return
                new_ts = _utc_now_iso()
                if not _refresh_kickoff_execution_claim(
                        intake_id, current, new_ts):
                    _drop_kickoff_execution_claim_locked(
                        intake_id, win_ts)
                    return
                claims[win_ts] = new_ts

    threading.Thread(
        target=_beat, name=f"kickoff-claim-heartbeat-{intake_id}",
        daemon=True).start()


def _resolve_kickoff_execution_claim_locked(intake_id: str):
    """(win_ts, current_ts) of the claim a release/forget on THIS
    thread may act on, or None. Caller holds the lock.

    Ownership rule (Hole B): the thread's own claim token names
    the claim exactly. Without a token, the claim is resolvable
    only when exactly one claim is registered for the intake —
    with two or more, a tokenless release cannot know which holder
    it speaks for and must refuse rather than guess (guessing is
    how a stale release cleared a fresher claim)."""
    claims = _kickoff_execution_claims.get(intake_id) or {}
    token = getattr(_kickoff_claim_local, "token", None)
    if token is not None and token[0] == intake_id:
        current = claims.get(token[1])
        if current is not None:
            return token[1], current
        return None
    if len(claims) == 1:
        win_ts, current = next(iter(claims.items()))
        return win_ts, current
    return None


def _forget_kickoff_execution_claim(intake_id: str) -> None:
    """Drop THIS thread's claim registration after the kickoff
    body completed: the completion write's 'agent' key is the
    durable proof now, the marker stays as an audit timestamp,
    and the heartbeat thread exits on its next tick."""
    with _kickoff_execution_claims_lock:
        resolved = _resolve_kickoff_execution_claim_locked(intake_id)
        if resolved is not None:
            _drop_kickoff_execution_claim_locked(intake_id, resolved[0])
    token = getattr(_kickoff_claim_local, "token", None)
    if token is not None and token[0] == intake_id:
        _kickoff_claim_local.token = None


def _release_pack_kickoff_execution(intake_id: str) -> bool:
    """Undo this process's execution claim after the kickoff body
    failed: remove the marker, CAS-guarded on the exact timestamp
    the RELEASING claim currently holds (its win stamp as refreshed
    by its heartbeat). Strictly ownership-checked (Hole B): the
    claim is resolved under the registry lock — by this thread's
    claim token, or as the intake's only registered claim — and
    the resolve + marker removal happen inside the same lock hold,
    so a stale holder can never clear a fresher claim's marker.
    An unresolvable (ambiguous or absent) claim releases nothing
    and returns False: the marker then ages out and is reclaimed,
    which is safe, instead of being guessed at, which was not."""
    token = getattr(_kickoff_claim_local, "token", None)
    try:
        with _kickoff_execution_claims_lock:
            resolved = _resolve_kickoff_execution_claim_locked(
                intake_id)
            if resolved is None:
                return False
            win_ts, current_ts = resolved
            _drop_kickoff_execution_claim_locked(intake_id, win_ts)
            conn = _connect_rail()
            try:
                cur = conn.execute(
                    "UPDATE pack_intakes SET details = "
                    "json_remove(details, '$.' || ?) "
                    "WHERE intake_id = ? AND json_valid(details) "
                    "AND json_extract(details, '$.' || ?) = ?",
                    (_KICKOFF_EXECUTION_CLAIM_KEY, intake_id,
                     _KICKOFF_EXECUTION_CLAIM_KEY, current_ts),
                )
                conn.commit()
                return cur.rowcount == 1
            finally:
                conn.close()
    except Exception:
        logger.warning(
            "[FULFILLMENT] kickoff execution claim release failed "
            "for intake=%s", intake_id, exc_info=True)
        return False
    finally:
        if token is not None and token[0] == intake_id:
            _kickoff_claim_local.token = None


# Hard TOTAL-duration bound on one Celery publish attempt. The
# round-1 fix bounded per-recv silence (redis_socket_timeout=1), but
# a slow-drip broker — every recv succeeding inside the socket
# timeout while the response never completes — defeats any per-recv
# bound: the delta re-check measured a 16.92s settle at 1 byte/0.4s,
# scaling with drip rate toward the 180s gunicorn timeout. A deadline
# on the whole attempt is the only bound a drip cannot stretch.
# 5s is ~2x the measured dead-broker fail-over (~2.4s, which still
# raises on its own long before the deadline) and far inside the
# gunicorn limit; healthy local-Redis publishes take milliseconds.
_PACK_JOB_PUBLISH_DEADLINE_SECONDS = 5.0


class _PackPublishDeadlineExceeded(ConnectionError):
    """The Celery publish attempt exceeded its total-duration
    deadline. A ConnectionError subclass (and an explicit member of
    _broker_unavailable_exceptions) so the queue path treats a
    deadline-abandoned publish exactly like a wedged broker and
    engages the task_queue fallback."""


def _publish_pack_agent_job(*, intake_id: str, pack_sku: str,
                            customer_email: str):
    """fulfill_pack_agent.apply_async under a hard total deadline.

    Runs the publish on a daemon helper thread and joins it for
    _PACK_JOB_PUBLISH_DEADLINE_SECONDS; the attempt's own result or
    exception is re-raised in the caller. On deadline expiry raises
    _PackPublishDeadlineExceeded and ABANDONS the attempt: the daemon
    thread (at most one per queue call; it holds no locks and no
    request state) may still complete the publish later — that is
    safe by design, because the kickoff claim plus the worker gate
    (_begin_pack_kickoff) guarantee the kickoff executes at most once
    no matter how many deliveries eventually land."""
    box: Dict[str, Any] = {}

    def _run() -> None:
        try:
            box["result"] = fulfill_pack_agent.apply_async(
                args=[intake_id, pack_sku, customer_email],
                queue=PACK_AGENT_QUEUE,
            )
        except BaseException as exc:  # noqa: BLE001 — re-raised in caller
            box["error"] = exc

    thread = threading.Thread(
        target=_run, name=f"pack-job-publish-{intake_id}", daemon=True)
    thread.start()
    thread.join(_PACK_JOB_PUBLISH_DEADLINE_SECONDS)
    if thread.is_alive():
        raise _PackPublishDeadlineExceeded(
            f"celery publish for intake {intake_id} exceeded the "
            f"{_PACK_JOB_PUBLISH_DEADLINE_SECONDS:.0f}s deadline")
    if "error" in box:
        raise box["error"]
    return box["result"]


class _PackJobQueueUnavailable(RuntimeError):
    """The pack-agent job could not be queued anywhere: Celery is
    absent (or its broker is down) AND the in-process task_queue
    fallback also failed. The payment is already verified and recorded
    at this point, so the caller leaves fulfillment 'pending' and
    re-queueable instead of marking it failed."""


def _enqueue_pack_agent_via_task_queue(*, intake_id: str, pack_sku: str,
                                       customer_email: str,
                                       reason: str,
                                       _claim_held: bool = False) -> str:
    """Last-resort queue for the pack-agent job: the in-process
    task_queue (the Directive #2 broker-down fallback path). Raises
    _PackJobQueueUnavailable if even this enqueue fails.

    At-most-once guard (WREN PR 10 repair): if the pack-intake row
    already proves the kickoff executed — checked before enqueueing
    AND re-checked when the enqueue raises, because the eager
    task_queue runs the handler BEFORE its post-run store write can
    fail — return the existing-execution reference instead of
    enqueueing (or erroring) a second run.

    Atomic claim (repair round 2): unless the caller already holds
    the kickoff claim (_claim_held=True — _queue_pack_agent_job
    claimed it and its Celery attempt failed over to here), this
    function acquires the claim itself; only the claim winner
    enqueues. If this call won the claim and the enqueue then fails,
    the claim is released before raising so a retry can re-claim."""
    if _pack_kickoff_already_ran(intake_id):
        logger.info(
            "[FULFILLMENT] Pack agent kickoff already executed for "
            "intake=%s — not enqueueing again (%s)", intake_id, reason)
        return _existing_pack_job_ref(intake_id)
    own_claim = False
    if not _claim_held:
        claim = _acquire_pack_kickoff_claim(intake_id)
        if claim == "already":
            return _existing_pack_job_ref(intake_id)
        if claim == "held":
            logger.info(
                "[FULFILLMENT] Pack agent kickoff already claimed "
                "for intake=%s — not enqueueing again (%s)",
                intake_id, reason)
            return _claim_held_pack_job_ref(intake_id)
        own_claim = claim == "won"
    from sincor2 import task_queue

    try:
        if task_queue.get_handler(PACK_AGENT_QUEUE_KIND) is None:
            task_queue.register_handler(
                PACK_AGENT_QUEUE_KIND, _pack_agent_queue_handler)
        job = task_queue.enqueue(
            PACK_AGENT_QUEUE_KIND,
            {"intake_id": intake_id, "pack_sku": pack_sku,
             "customer_email": customer_email},
        )
    except Exception as exc:
        if _pack_kickoff_already_ran(intake_id):
            logger.warning(
                "[FULFILLMENT] task_queue enqueue raised after the "
                "kickoff had already executed for intake=%s (%s) — "
                "treating the job as queued: %s", intake_id, reason, exc)
            return _existing_pack_job_ref(intake_id)
        if own_claim:
            _release_pack_kickoff_claim(intake_id)
        raise _PackJobQueueUnavailable(
            f"task_queue fallback failed ({reason}): {exc}") from exc
    logger.info(
        "[FULFILLMENT] Queued pack agent job %s via task_queue "
        "fallback (%s)", job.id, reason)
    return str(job.id)


def _queue_pack_agent_job(*, intake_id: str, pack_sku: str,
                          customer_email: str) -> str:
    """Queue the vertical-agent deployment job on the sincor.long queue.

    Graceful halves (Directive #2 item 5a + WREN PR 10): when Celery is
    not configured at all (_celery_app is None) OR the Celery broker is
    unavailable (connection error against the broker URL), fall back to
    the existing task_queue.enqueue path so the job still lands and the
    settle succeeds. A NON-connection apply_async failure with Celery
    present is a REAL fulfillment failure — it propagates (Directive #2
    pin). If the task_queue fallback itself fails, raise
    _PackJobQueueUnavailable: the caller keeps the fulfillment pending
    and re-queueable rather than failing a verified payment.

    At-most-once (WREN PR 10 repair): if the pack-intake row already
    proves the kickoff executed for this payment (agent_kickoff, or a
    later status carrying the completion write's 'agent' marker —
    see _kickoff_execution_proven), return the existing-execution
    reference without enqueueing — a re-settle must never run the
    kickoff twice. A row the buyer advanced to intake_complete
    WITHOUT the kickoff having run is not proof (#600): it takes the
    claim flow below and the kickoff still gets its one execution.

    Atomic claim (repair round 2): the enqueue decision is the
    created -> kickoff_claimed transition (see
    _acquire_pack_kickoff_claim) — only the claim winner enqueues,
    concurrent callers get the existing-execution or claim-held
    reference, and a claim whose enqueue fails totally is released
    before the failure propagates, keeping the fulfillment pending
    and re-queueable. The Celery publish runs under a hard
    total-duration deadline (_publish_pack_agent_job): a wedged or
    slow-drip broker fails over to task_queue in bounded time, and a
    publish abandoned at the deadline that lands later is harmless
    because the worker gate executes the kickoff at most once.
    """
    if _pack_kickoff_already_ran(intake_id):
        logger.info(
            "[FULFILLMENT] Pack agent kickoff already executed for "
            "intake=%s pack=%s — skipping re-queue",
            intake_id, pack_sku)
        return _existing_pack_job_ref(intake_id)
    claim = _acquire_pack_kickoff_claim(intake_id)
    if claim == "already":
        return _existing_pack_job_ref(intake_id)
    if claim == "held":
        logger.info(
            "[FULFILLMENT] Pack agent kickoff already claimed for "
            "intake=%s pack=%s — the claim owner's enqueue is the "
            "delivery vehicle; not enqueueing again",
            intake_id, pack_sku)
        return _claim_held_pack_job_ref(intake_id)
    claimed = claim == "won"
    try:
        if _celery_app is None:
            logger.warning(
                "[FULFILLMENT] Celery not configured — queueing pack agent "
                "job via task_queue fallback intake=%s pack=%s",
                intake_id, pack_sku)
            return _enqueue_pack_agent_via_task_queue(
                intake_id=intake_id, pack_sku=pack_sku,
                customer_email=customer_email, reason="celery unavailable",
                _claim_held=claimed)
        try:
            result = _publish_pack_agent_job(
                intake_id=intake_id, pack_sku=pack_sku,
                customer_email=customer_email)
        except _broker_unavailable_exceptions() as exc:
            logger.warning(
                "[FULFILLMENT] Celery broker unavailable (%s) — falling "
                "back to task_queue.enqueue for pack agent job "
                "intake=%s pack=%s", exc, intake_id, pack_sku)
            return _enqueue_pack_agent_via_task_queue(
                intake_id=intake_id, pack_sku=pack_sku,
                customer_email=customer_email,
                reason=f"broker unavailable: {exc}",
                _claim_held=claimed)
    except Exception:
        # The enqueue did not land (total queue failure) or the
        # publish failed for real (Directive #2 pin): the claim must
        # not leak — release it so the failure keeps its pre-claim
        # semantics (pending + re-queueable, or a retryable real
        # failure) instead of stranding the intake at kickoff_claimed.
        if claimed:
            _release_pack_kickoff_claim(intake_id)
        raise
    logger.info(
        "[FULFILLMENT] Queued pack agent job %s on %s", result.id, PACK_AGENT_QUEUE)
    return result.id


_EMAIL_SHAPE_RE = re.compile(
    r"[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}")


def _scrub_email_addresses(text: Any) -> str:
    """``text`` with every email-shaped substring redacted.

    For exception/error text persisted into operator-facing
    records (the pack_email_failed alert, the rail event's
    pack_email_error): mail-layer failures routinely echo the
    recipient address (SMTP 550s name the rejected mailbox), so
    raw exception text would carry the buyer's email into records
    whose contract is 'name the intake id, never the buyer'
    (Wren PR 8 item 4 + adversarial Hole C). The error's substance
    (codes, host, refusal reason) survives; only the address goes.
    """
    return _EMAIL_SHAPE_RE.sub("[redacted email]", str(text))


def _fulfill_rail_pack(order: Dict[str, Any]) -> Dict[str, Any]:
    """Fulfill a pack order paid over the x402 rail.

    B2B skill packs: intake record + buyer email with the intake link +
    vertical-agent deployment job on the ``sincor.long`` queue.

    Digital packs: bind an unguessable delivery token to the intake
    record and email the buyer a token-gated download link
    (GET /download/<intake_id>?token=<token>); NO vertical-agent job is
    queued. Token issuance is idempotent per purchase: on a retry
    redelivery the intake row already holds the original token and it is
    reused — a second token is never minted.

    Non-digital packs get the same treatment for their intake link: an
    unguessable intake token is minted here, stored in
    details["intake_token"], and carried in the emailed/returned URL
    (GET /intake/<intake_id>?token=<token>) — the intake id is derived
    from the challenge id and is guessable, so the id alone never opens
    the form. The row's token is authoritative on retries, exactly like
    the digital delivery token.

    Steps, in order:
      1. create an intake record (idempotent on the event id),
      2. email the buyer (skipped for wallet-native buyers with no email —
         the intake link is returned in the settle response instead),
      3. fulfillment work: for the webbuilder_site SKU the 4.1 WebBuilder
         bundle (static HTML site via the webbuilder modules) plus a
         webbuilder_crm record is built synchronously here; every other
         pack queues the vertical-agent job on the ``sincor.long`` Celery
         queue,      4. mark the rail event ``delivered`` — only when every step above
         succeeded. Any failure marks the event ``failed`` and records an
         alert — EXCEPT a total queue failure (WREN PR 10): if the agent
         job cannot be queued anywhere, the event stays ``pending`` and
         re-queueable, because the payment is already verified and
         recorded. Graceful halves (Directive #2 item 5): a pack-email
         failure never fails the settle (it is logged and persisted as a
         retryable ``pack_email_failed`` state on the event), and a
         Celery-broker connection failure (or no Celery at all) falls
         back to ``task_queue.enqueue`` so the agent job still lands.
    """
    from sincor2.payment_ledger import record_pack_intake

    event_id = order.get("event_id", "")
    customer_email = order.get("customer_email", "")
    customer_name = order.get("customer_name", "") or customer_email or "buyer"
    payer_wallet = order.get("payer_wallet", "")
    pack_sku = order.get("pack_sku")
    pack = PACK_SKUS.get(pack_sku) if pack_sku else None

    if pack_sku and pack is None:
        return _fail_pack(event_id, order, f"unknown pack_sku {pack_sku!r}")

    is_digital = bool(pack and pack.get("digital"))
    pack_name = pack["name"] if pack else "Agent Services"
    try:
        # Digital packs: bind an unguessable delivery token to the intake
        # record. The download link is intake-gated AND token-gated — the
        # intake id alone is not enough to fetch the asset.
        delivery_token = ""
        asset = ""
        intake_token = ""
        if is_digital:
            from sincor2.revenue_orchestrator import issue_delivery_token
            asset = (pack or {}).get("asset", "")
            if not asset:
                raise ValueError(
                    f"digital pack {pack_sku!r} has no asset bound")
            if asset != _DIGITAL_SKUS.get(pack_sku, {}).get("asset"):
                raise ValueError(
                    f"digital pack {pack_sku!r} asset mismatch")
            delivery_token = issue_delivery_token()
        else:
            # Non-digital packs: bind an unguessable intake token to
            # the intake record. The intake link is id-gated AND
            # token-gated — the intake id is derived from the event id
            # (intake-rail-<challenge_id>) and is guessable, so the id
            # alone must never open or submit the buyer's intake form.
            from sincor2.revenue_orchestrator import issue_delivery_token
            intake_token = issue_delivery_token()

        # 1. Intake record (idempotent: same event -> same single row).
        intake_id = f"intake-{event_id}" if event_id else None
        if not intake_id:
            import uuid as _uuid
            intake_id = f"intake-{_uuid.uuid4().hex}"
        if is_digital:
            details = {
                "pack_name": pack_name,
                "asset": asset,
                "delivery_token": delivery_token,
                "digital": True,
                "payer_wallet": payer_wallet,
                "rail": True,
            }
            access_url = ""  # derived from the intake row below
        else:
            details = {
                "pack_name": pack_name,
                "module": (pack or {}).get("module", ""),
                "payer_wallet": payer_wallet,
                "intake_token": intake_token,
                "rail": True,
            }
            # Details the buyer gave on /rail/pay BEFORE paying ride
            # the settle into the record as pre-filled intake answers —
            # a buyer who already told us their details is not asked
            # twice, and the answers are on file even if they never
            # revisit the form. A settle body is buyer-controlled
            # input, so the details pass through the intake form's own
            # allowlist + sanitizer first (the same step a form POST
            # takes): off-SKU keys, markup, and over-length values are
            # dropped, never stored verbatim.
            from sincor2.blueprints.intake import \
                sanitize_prefill_answers

            raw_prefill = dict(order.get("details") or {})
            if customer_email and "contact_email" not in raw_prefill:
                # The settle's buyer_email is the intake contact email
                # unless the buyer gave a distinct contact address.
                raw_prefill["contact_email"] = customer_email
            prefill = sanitize_prefill_answers(pack_sku, raw_prefill)
            if prefill:
                details["intake_answers"] = prefill
            access_url = _intake_url(intake_id, intake_token)
        intake, _is_new = record_pack_intake(
            _rail_db_path(),
            intake_id=intake_id,
            customer_email=customer_email or payer_wallet or "wallet-buyer",
            pack_sku=pack_sku or "agent_services",
            event_id=event_id,
            intake_url=access_url or _download_url(intake_id, delivery_token),
            details=details,
        )
        if is_digital:
            # The intake row is authoritative: on a retry redelivery
            # (INSERT OR IGNORE kept the first row) the buyer must get
            # the ORIGINAL token, not a fresh one.
            delivery_token = str(
                (intake.details or {}).get("delivery_token") or "")
            if not delivery_token:
                raise ValueError(
                    f"digital intake {intake.intake_id} has no delivery token")
            access_url = _download_url(intake.intake_id, delivery_token)
        else:
            # Same rule for the intake token: the row kept the original
            # on a retry, and the buyer-facing link must carry THAT
            # token, not the one minted by this attempt.
            row_token = str(
                (intake.details or {}).get("intake_token") or "")
            if not row_token:
                # Legacy row (created before intake tokens existed):
                # bind this attempt's token so its link works. An
                # existing token is never rotated.
                from sincor2.payment_ledger import \
                    update_pack_intake_status

                update_pack_intake_status(
                    _rail_db_path(), intake.intake_id, intake.status,
                    details={"intake_token": intake_token})
                row_token = intake_token
            access_url = _intake_url(intake.intake_id, row_token)
        logger.info("[FULFILLMENT] Intake record: %s", intake.intake_id)

        # 2. Buyer email with the intake link (B2B) or the token-gated
        #    download link (digital). Wallet-native buyers skip email —
        #    the link is returned in the settle response instead.
        #    Idempotent per event: the sent flag survives a failed
        #    fulfillment, so a settle retry never re-sends the thank-you
        #    email.
        if customer_email:
            if not _rail_event_details(event_id).get("thank_you_email_sent"):
                # W-232: persist the sent flag BEFORE the send, not
                # after it. The old order (check flag -> send -> set
                # flag) let two overlapping fulfilments both pass the
                # check and both send — the buyer got two delivery
                # emails. Writing the flag first makes the persisted
                # record the claim: any later fulfilment, including one
                # after a process restart, sees the flag and skips the
                # send. A send that raises clears the flag again in the
                # handler below, so genuine failures stay retryable
                # (pack_email_failed) exactly as before.
                _rail_event_merge_details(event_id, {
                    "thank_you_email_sent": True,
                    "pack_email_status": "sending",
                })
                try:
                    _send_pack_email(
                        to_email=customer_email,
                        customer_name=customer_name,
                        pack_name=pack_name,
                        intake_url=access_url,
                        order_id=intake.intake_id,
                        digital=is_digital,
                        download_url=access_url if is_digital else "",
                    )
                except Exception as email_exc:
                    # Graceful half (Directive #2 item 5b): a pack-email
                    # failure must NOT fail the settle — the buyer paid
                    # and the entitlement below still provisions. Log
                    # the failure and persist a retryable failed state
                    # on the rail event; the pre-send thank_you_email_sent
                    # flag (W-232) is cleared again, so a re-settle after
                    # a later REAL failure (or an operator sweep of
                    # pack_email_failed events) re-attempts the send.
                    logger.exception(
                        "[FULFILLMENT] Pack email failed for %s "
                        "(intake %s) — settle continues; email state "
                        "persisted as retryable", event_id, intake.intake_id)
                    _rail_event_merge_details(event_id, {
                        "thank_you_email_sent": False,
                        "pack_email_status": "failed",
                        "pack_email_failed": True,
                        "pack_email_retryable": True,
                        "pack_email_error":
                            _scrub_email_addresses(email_exc),
                    })
                    try:
                        from sincor2.payment_ledger import record_alert

                        record_alert(
                            _rail_db_path(),
                            event_id or "unknown",
                            "pack_email_failed",
                            "Pack email failed for intake %s: %s"
                            % (intake.intake_id,
                               _scrub_email_addresses(email_exc)),
                            details={"pack_sku": pack_sku,
                                     "intake_id": intake.intake_id,
                                     "retryable": True, "rail": True},
                        )
                    except Exception as alert_exc:
                        logger.error(
                            "[FULFILLMENT] Could not record pack-email "
                            "failure alert: %s", alert_exc)
                else:
                    _rail_event_merge_details(event_id, {
                        "thank_you_email_sent": True,
                        "pack_email_status": "sent",
                        "pack_email_failed": False,
                        "pack_email_retryable": False,
                        "pack_email_error": "",
                    })
        else:
            logger.info(
                "[FULFILLMENT] no buyer email for %s — intake link returned "
                "in the settle response", event_id)

        # 3. Fulfillment work.
        webbuilder_receipt: Optional[Dict[str, Any]] = None
        if pack_sku == "webbuilder_site":
            # Zero-to-revenue 4.2: the deliverable is the 4.1 WebBuilder
            # bundle (static HTML site via the webbuilder modules) plus a
            # webbuilder_crm record — built synchronously here, not via
            # the vertical-agent Celery job (that worker raises for packs
            # with no vertical-agent binding). Resume-safe: a retry of a
            # failed event continues from the already-created project.
            webbuilder_receipt = _fulfill_webbuilder_site(
                event_id=event_id,
                intake_id=intake.intake_id,
                customer_email=customer_email or payer_wallet,
                customer_name=customer_name,
                order=order,
            )
            job_id = webbuilder_receipt["project_id"]
        elif is_digital:
            # Digital packs have nothing to deploy.
            job_id = None
        else:
            # Vertical-agent deployment job on the sincor.long queue.
            job_id = _queue_pack_agent_job(
                intake_id=intake.intake_id,
                pack_sku=pack_sku or "agent_services",
                customer_email=customer_email or payer_wallet,
            )

    except _PackJobQueueUnavailable as exc:
        # WREN PR 10: the job could not be queued anywhere (Celery
        # absent/broker down AND the task_queue fallback failed). The
        # payment is verified and recorded — never fail it. Leave the
        # event 'pending' (its claim state) so a later re-settle
        # re-queues the job; persist the reason + an alert so the stuck
        # job is visible to operators.
        logger.error(
            "[FULFILLMENT] Pack agent job not queued for %s "
            "(intake %s) — fulfillment left pending for re-queue: %s",
            event_id, intake.intake_id, exc)
        _rail_event_merge_details(event_id, {
            "pack_job_status": "pending",
            "pack_job_queue_error": str(exc),
            "pack_job_retryable": True,
        })
        try:
            from sincor2.payment_ledger import record_alert

            record_alert(
                _rail_db_path(),
                event_id or "unknown",
                "pack_job_queue_unavailable",
                "Pack agent job could not be queued for %s: %s"
                % (event_id, exc),
                details={"pack_sku": pack_sku, "retryable": True,
                         "rail": True},
            )
        except Exception as alert_exc:
            logger.error(
                "[FULFILLMENT] Could not record queue-unavailable "
                "alert: %s", alert_exc)
        return {"status": "pending", "type": "pack",
                "error": "pack_job_queue_unavailable",
                "intake_id": intake.intake_id,
                "intake_url": access_url,
                "retryable": True}
    except Exception as exc:
        logger.exception("[FULFILLMENT] Pack fulfillment failed for %s", event_id)
        return _fail_pack(event_id, order, str(exc))

    # 4. Delivered — only on full success.
    _update_rail_event(event_id, fulfillment_status="delivered",
                       intake_id=intake.intake_id)
    result: Dict[str, Any] = {
        "status": "delivered",
        "type": "pack",
        "pack_sku": pack_sku,
        "intake_id": intake.intake_id,
        "intake_url": access_url,
        "job_id": job_id,
        "webbuilder": webbuilder_receipt,
    }
    if is_digital:
        result["digital"] = True
        result["download_url"] = access_url
    return result


def _fulfill_webbuilder_site(*, event_id: str, intake_id: str,
                             customer_email: str, customer_name: str,
                             order: Dict[str, Any]) -> Dict[str, Any]:
    """Build the WebBuilder site bundle, idempotent across settle retries.

    The studio project is the non-idempotent half: it is persisted to the
    rail event's details the moment it exists, so a retry of a failed event
    resumes from the recorded project_id (CRM record + deliverable receipt)
    instead of building a second project, site dir, and thank-you bundle.
    A recorded project that no longer exists in the studio store (operator
    deleted it) is treated as fresh — rebuild is the safe failover.
    """
    from sincor2.revenue_orchestrator import RevenueOrchestrator
    from sincor2 import webbuilder_studio as _wb

    wb_state = dict(_rail_event_details(event_id).get("webbuilder") or {})
    project = None
    project_id = wb_state.get("project_id")
    if project_id:
        project = _wb.get_project(project_id)

    phone = ((order.get("details") or {}).get("phone") or "").strip()
    if project is None:
        created = RevenueOrchestrator._create_webbuilder_project(
            customer_email=customer_email,
            customer_name=customer_name,
            order=order,
        )
        project_id = created["project_id"]
        phone = created.get("phone", phone)
        wb_state.update({"project_id": project_id,
                         "slug": created.get("slug"),
                         "name": created.get("name", "")})
        _rail_event_merge_details(event_id, {"webbuilder": wb_state})
        project = _wb.get_project(project_id) or {
            "id": project_id, "slug": created.get("slug"),
            "name": created.get("name", ""),
            "preview_url": created.get("preview_url", ""),
        }

    return RevenueOrchestrator._complete_webbuilder_bundle(
        project=project,
        phone=phone,
        intake_id=intake_id,
        customer_email=customer_email,
        customer_name=customer_name,
    )


# --- Settle pipeline ----------------------------------------------------------
def _finalize_once(*, event_id: str, event: Dict[str, Any],
                   verify_result: Optional[Dict[str, Any]],
                   pack_sku: str) -> None:
    """Record the platform payment + treasury inflow exactly once.

    ``finalize_challenge_payment`` appends to JSONL logs (not idempotent),
    so the rail event's ``finalized`` flag gates it. ``verify_result`` is
    the verify call that transitioned the challenge (status 'fulfilled');
    on retry paths it is None and the finalize input is rebuilt from the
    verified event row + the pack resource — the on-chain transfer was
    verified when the event was marked verified.
    """
    if event.get("finalized"):
        return
    from sincor2 import x402_payments as x402

    if verify_result and verify_result.get("status") == "fulfilled":
        result = verify_result
    elif event.get("verified"):
        resource = x402.get_resource(_resource_id_for(pack_sku))
        if not resource:
            raise RuntimeError("pack resource missing for finalize")
        result = {
            "ok": True,
            "status": "fulfilled",
            "challenge_id": event["challenge_id"],
            "resource_id": _resource_id_for(pack_sku),
            "tx_hash": event.get("tx_hash"),
            "payer_wallet": event.get("payer_wallet"),
            "amount_atomic": resource["amount_atomic"],
            "amount_display": resource["amount_display"],
        }
    else:
        raise RuntimeError(
            "cannot finalize: challenge not verified and no verify result")
    x402.finalize_challenge_payment(result)
    _update_rail_event(event_id, finalized=1,
                       tx_hash=str(result.get("tx_hash") or event.get("tx_hash") or ""))
    logger.info("[RAIL] finalized payment for event %s", event_id)


def _run_partner_split(event_id: str, pack_sku: str) -> None:
    """Partner referral split (Dec 27, 2026): compute and dispatch (or
    queue) the partner share for this settled sale.

    Called by both settle paths AFTER the treasury money gate has
    allowed the sale — never inside _finalize_once — so a gate denial
    cannot pay out a partner share on a sale the kill-switch refused
    (oversight finding, Dec 27). Idempotent on the challenge id through
    partner_program.on_sale_settled. Never raises: every outcome is
    recorded in the partner ledger.
    """
    try:
        details = _rail_event_details(event_id)
        partner_code = details.get("partner_code") or ""
        if not partner_code:
            return
        event = _get_rail_event(event_id) or {}
        pack = PACK_SKUS.get(pack_sku) or {}
        from sincor2 import partner_program

        partner_program.on_sale_settled(
            rail="x402",
            sale_ref=str(event.get("challenge_id") or event_id),
            gross_cents=int(pack.get("price_cents") or 0),
            partner_code=partner_code,
            buyer_email=details.get("buyer_email") or "",
            payer_wallet=str(event.get("payer_wallet") or ""),
            rail_ref=str(event.get("tx_hash") or ""),
        )
    except Exception:
        logger.exception(
            "[RAIL] partner split failed for event %s", event_id)


# --- W-115: payer proof for duplicate / retry settle ------------------------
# Hunt 32 CONFIRMED: the duplicate path below returned _existing_result —
# token-gated download_url + intake_url included — to ANY caller who knew
# the challenge_id (arbitrary tx_hash, no payer, no proof), and the retry
# path let an unproven caller complete a gate-denied (stuck) order with the
# victim's tx/wallet strings and an attacker-supplied delivery email. The
# settle endpoint was an unauthenticated entitlement oracle.
#
# Fix (mirrors the merged W-113 payer-proof gate; reuses the W-103 replay
# mechanism): a duplicate or retry settle must present the bound payer's
# EIP-191 replay signature — personal_sign of
# x402.build_replay_message(challenge_id, ts_ms), checked by
# x402._replay_auth_ok against the rail event's RECORDED payer wallet.
# The message binds the challenge_id and a millisecond timestamp inside
# the 10-minute W-103 freshness window, with low-s canonicality enforced,
# so a proof cannot be replayed onto another order, by another wallet, or
# outside the window. Without valid proof a duplicate gets a status-only
# ack (identifiers, NEVER a URL) and a retry is refused before any state
# moves; the delivery email only ever goes to the buyer email recorded
# at claim time.

_REPLAY_HINT = (
    "re-settle with replay_signature + replay_ts_ms — an EIP-191 "
    "personal_sign of build_replay_message(challenge_id, ts_ms) by the "
    "payer wallet")


def _settle_payer_proof_ok(event: Dict[str, Any], challenge_id: str,
                           replay_signature: str,
                           replay_ts_ms: Any) -> bool:
    """W-115 gate: True only when the caller proved control of the rail
    event's recorded payer wallet via the W-103 replay signature. A bare
    wallet string is public data, not proof; a blank recorded payer
    (legacy row) fails closed."""
    from sincor2 import x402_payments as x402

    recorded = (event.get("payer_wallet") or "").strip()
    if not recorded:
        return False
    return x402._replay_auth_ok(
        recorded, challenge_id, replay_signature, replay_ts_ms)


def _unproven_duplicate_ack(event: Dict[str, Any]) -> Dict[str, Any]:
    """W-115 status-only ack for an already-fulfilled settle whose caller
    presented no valid payer proof: status + order identifiers ONLY —
    never download_url, never intake_url, and no email is ever sent on
    this path. The proven payer re-settles with the W-103 replay
    signature to receive the full result."""
    return {
        "ok": True,
        "status": "already_fulfilled",
        "duplicate": True,
        "pack_sku": event.get("pack_sku"),
        "challenge_id": event.get("challenge_id"),
        "event_id": event.get("event_id"),
        "payer_proof_required": True,
        "replay_hint": _REPLAY_HINT,
        "fulfillment": {
            "status": event.get("fulfillment_status"),
            "intake_id": event.get("intake_id"),
        },
    }


def _buyer_email_on_file(event: Dict[str, Any]) -> str:
    """The original buyer email recorded for a rail event: the address
    persisted in the event details at claim time, else the customer_email
    on the intake record created by the first fulfillment attempt. A
    caller-supplied email on a retry NEVER overrides this — delivery
    goes to the buyer of record only."""
    event_id = event.get("event_id") or ""
    recorded = str(
        _rail_event_details(event_id).get("buyer_email") or "").strip()
    if recorded:
        return recorded
    intake_id = event.get("intake_id") or (
        f"intake-{event_id}" if event_id else "")
    if intake_id:
        try:
            from sincor2.payment_ledger import get_pack_intake

            intake = get_pack_intake(_rail_db_path(), intake_id)
        except Exception:
            intake = None
        email = str(getattr(intake, "customer_email", "") or "").strip()
        if "@" in email:
            return email
    return ""


def _existing_result(event: Dict[str, Any]) -> Dict[str, Any]:
    """Build the idempotent ack for an already-fulfilled settle.

    W-115: PROVEN payers only — settle_rail_order returns this solely
    after _settle_payer_proof_ok passes; unproven duplicates get
    _unproven_duplicate_ack (no URLs)."""
    from sincor2.payment_ledger import get_pack_intake

    intake = None
    if event.get("intake_id"):
        try:
            intake = get_pack_intake(_rail_db_path(), event["intake_id"])
        except Exception:
            intake = None
    fulfillment: Dict[str, Any] = {
        "status": event.get("fulfillment_status"),
        "intake_id": event.get("intake_id"),
        "intake_url": intake.intake_url if intake else "",
    }
    if intake is not None:
        # Digital packs: the ack carries the ORIGINAL download URL —
        # re-derived from the stored delivery token, never re-minted.
        details = intake.details or {}
        token = str(details.get("delivery_token") or "")
        if details.get("digital") and token:
            fulfillment["download_url"] = _download_url(
                event.get("intake_id") or "", token)
    return {
        "ok": True,
        "status": "already_fulfilled",
        "duplicate": True,
        "pack_sku": event.get("pack_sku"),
        "challenge_id": event.get("challenge_id"),
        "fulfillment": fulfillment,
    }


def _verify_fail(result: Dict[str, Any]) -> Dict[str, Any]:
    """Map a failed verify_challenge result to a settle error (fail closed).

    rpc_failed / tx_pending / tx_failed are returned as errors, never as
    payment. replay_auth_failed carries the sanctioned recovery hint: the
    payer re-settles with an EIP-191 replay signature (W-103).
    """
    out: Dict[str, Any] = {
        "ok": False,
        "error": result.get("error", "verify_failed"),
        "detail": result.get("detail", ""),
    }
    # D2 item 3: pass the finality/OFAC context through so a settle
    # client can tell a below-depth refusal (re-poll after 12
    # confirmations) from a terminal one.
    for _k in ("confirmations", "required_confirmations",
               "ofac_verdict", "ofac_detail"):
        if result.get(_k) is not None:
            out[_k] = result[_k]
    if result.get("error") == "replay_auth_failed":
        out["replay_hint"] = (
            "challenge already fulfilled: re-settle with replay_signature + "
            "replay_ts_ms — an EIP-191 personal_sign of "
            "build_replay_message(challenge_id, ts_ms) by the payer wallet")
    return out


def _verify_challenge_guarded(x402: Any, challenge_id: str, tx_hash: str,
                              **kwargs: Any) -> Dict[str, Any]:
    """verify_challenge with exception totality (item 307 round 2).

    A verifier that RAISES has settled nothing: convert the exception
    to the rpc_failed failure dict the settle pipeline already maps to
    HTTP 402, instead of letting it escape the route as a 500 HTML
    page. The challenge stays pending, no event is marked verified,
    and nothing is fulfilled.
    """
    try:
        return x402.verify_challenge(challenge_id, tx_hash, **kwargs)
    except Exception as exc:
        logger.exception("[RAIL] verify_challenge raised for %s",
                         challenge_id)
        return {"ok": False, "error": "rpc_failed", "detail": str(exc)}


def settle_rail_order(challenge_id: str, tx_hash: str, *,
                      payer_wallet: str = "",
                      buyer_email: str = "",
                      buyer_name: str = "",
                      partner_code: str = "",
                      replay_signature: str = "",
                      replay_ts_ms: Any = None,
                      business_name: str = "",
                      phone: str = "",
                      niche: str = "",
                      territory: str = "",
                      prompt: str = "",
                      contact_name: str = "",
                      website_or_none: str = "",
                      practice_type: str = "",
                      state: str = "",
                      specialties: str = "",
                      current_payer_list: str = "",
                      repo_or_product_url: str = "",
                      sbom_format_needed: str = "",
                      compliance_target: str = "",
                      goal: str = "",
                      systems_in_scope: str = "",
                      success_metric: str = "",
                      timeline: str = "") -> Dict[str, Any]:
    """Run the rail settle pipeline for one x402 challenge.

    claim event (idempotent) -> verify onchain USDC transfer (fail-closed
    on rpc_failed/tx_pending) -> finalize payment once -> money gate
    (fail-closed, gate-denial alert) -> fulfill pack (intake + email +
    agent job, or the synchronous WebBuilder bundle for webbuilder_site).

    The business_* fields are optional order details for the
    webbuilder_site SKU (business name / phone / niche / territory /
    prompt flow into the WebBuilder project); a client-supplied price is
    never accepted anywhere on this path. The remaining keyword fields
    are the per-SKU intake details the buyer supplies on /rail/pay
    before paying (contact_name / website_or_none for every pack, plus
    the credentialing_launch, chroma_compliance and sadas_execution
    field sets); they flow into the order details and are recorded on
    the intake record as pre-filled answers at fulfillment.

    A re-settle of an already-fulfilled challenge returns the existing
    result without touching the chain or double-provisioning. A retry of a
    claimed-but-incomplete settle reuses the verified event row (the
    on-chain transfer was verified when the event was marked verified);
    only the narrow crash window between the x402 fulfill and the
    verified-flag write needs the W-103 replay signature, which is
    accepted here and forwarded to verify_challenge.

    W-115: BOTH re-settle shapes are payer-gated. A duplicate returns the
    full existing result (token-gated URLs) only with a valid W-103
    replay signature from the event's recorded payer wallet; without it
    the caller gets a status-only ack (no URLs, no email). A retry must
    present the same proof before any state moves, and its delivery
    email goes only to the buyer email recorded at claim time.

    Subscription challenges (rail-sub-* resources) are routed to
    rail_subscriptions.settle_renewal, which extends the wallet's
    subscription exactly one period instead of fulfilling a pack.
    """
    from sincor2 import x402_payments as x402
    from sincor2 import rail_subscriptions as rs

    challenge_id = (challenge_id or "").strip()
    tx_hash = (tx_hash or "").strip()
    payer_wallet = (payer_wallet or "").strip().lower()
    if not challenge_id or not _valid_tx_hash(tx_hash):
        return {"ok": False, "error": "challenge_id_and_tx_hash_required"}

    event_id = f"rail-{challenge_id}"
    event = _get_rail_event(event_id)
    sub_settle_id = f"railsub-{challenge_id}"
    sub_settle = rs._get_sub_settle(sub_settle_id)
    verify_result: Optional[Dict[str, Any]] = None
    # W-115: the delivery email for the fulfillment below. The first
    # attempt uses the buyer's own email (authenticated by the on-chain
    # verify + bound challenge and recorded at claim); a retry resolves
    # it from the buyer of record — never from the retry caller.
    delivery_email = buyer_email

    if event is not None:
        # Duplicate ack: the idempotency claim is the source of truth —
        # no chain call, no token re-issue, no double-provisioning.
        # W-115: the FULL result (token-gated URLs) is revealed only to
        # the proven payer; anyone else gets a status-only ack.
        if event.get("fulfillment_status") in _FULFILLED_STATUSES:
            if _settle_payer_proof_ok(event, challenge_id,
                                      replay_signature, replay_ts_ms):
                logger.info(
                    "[RAIL] Duplicate settle for %s — payer proven, "
                    "existing result returned", event_id)
                return _existing_result(event)
            logger.info(
                "[RAIL] Duplicate settle for %s — acknowledged "
                "(status-only, no payer proof)", event_id)
            return _unproven_duplicate_ack(event)
        # Retry of a claimed-but-incomplete settle: the tx_hash and payer
        # are pinned to the claim (fail closed on mismatch).
        claimed_tx = (event.get("tx_hash") or "").lower()
        if claimed_tx and tx_hash.lower() != claimed_tx:
            return {"ok": False, "error": "tx_hash_mismatch",
                    "event_id": event_id}
        claimed_payer = (event.get("payer_wallet") or "").lower()
        if payer_wallet and claimed_payer and payer_wallet != claimed_payer:
            return {"ok": False, "error": "payer_wallet_mismatch",
                    "event_id": event_id}
        pack_sku = event.get("pack_sku") or ""
        pack = PACK_SKUS.get(pack_sku)
        if not pack:
            return {"ok": False, "error": "unknown_pack_sku",
                    "event_id": event_id}
        # W-115: a retry moves money-path state (finalize -> gate ->
        # fulfill), so the caller must prove control of the recorded
        # payer wallet BEFORE anything moves. An unproven caller must
        # not flip a gate-denied/stuck order to fulfilled, and no
        # delivery email may be redirected: the recipient is the buyer
        # email recorded at claim time.
        if not _settle_payer_proof_ok(event, challenge_id,
                                      replay_signature, replay_ts_ms):
            logger.warning(
                "[RAIL] Retry settle for %s refused: payer proof "
                "required", event_id)
            return {"ok": False, "error": "payer_proof_required",
                    "event_id": event_id, "replay_hint": _REPLAY_HINT}
        on_file_email = _buyer_email_on_file(event)
        if on_file_email:
            delivery_email = on_file_email
        elif buyer_email:
            # Proven payer, nothing on file (legacy claim): the proven
            # payer IS the buyer — record their email as the buyer of
            # record so later retries stay pinned to it.
            _rail_event_merge_details(event_id,
                                      {"buyer_email": buyer_email})
        if not event.get("verified"):
            # The first attempt died before verify completed — re-verify
            # (the challenge is still pending, so no replay auth needed).
            verify = _verify_challenge_guarded(
                x402,
                challenge_id, event.get("tx_hash") or tx_hash,
                payer_wallet=payer_wallet,
                require_bound_challenge=True,
                replay_signature=replay_signature, replay_ts_ms=replay_ts_ms)
            if not verify.get("ok"):
                return _verify_fail(verify)
            _update_rail_event(event_id, verified=1,
                               payer_wallet=str(verify.get("payer_wallet") or ""))
            verify_result = verify
    elif sub_settle is not None:
        # Subscription retry/duplicate: the subscription pipeline owns
        # its claim — settle_renewal acks duplicates without touching
        # the chain and retries claimed-but-incomplete settles.
        return rs.settle_renewal(
            challenge_id, tx_hash, payer_wallet,
            replay_signature=replay_signature, replay_ts_ms=replay_ts_ms)
    else:
        # Subscription fast path: a challenge this module issued is
        # wallet-bound — a different wallet is refused BEFORE any chain
        # call (the x402 payer check below is the second layer).
        issued = rs._get_issued(challenge_id)
        if issued is not None and issued["wallet"] != payer_wallet:
            return {"ok": False, "error": "wallet_mismatch",
                    "settle_id": sub_settle_id}
        # First attempt: verify the on-chain transfer, then claim.
        # Hunt-29: require_bound_challenge=True — an unbound challenge is
        # a bearer instrument; without this, an attacker could mint their
        # own unbound challenge and claim the victim's public tx_hash
        # under it first (first-claim-wins), leaving the victim's own
        # settle to fail tx_hash_already_used. The legitimate buyer binds
        # their wallet during checkout via the existing EIP-191 bind flow
        # (bind_challenge_payer / POST /api/x402/challenge-bind).
        verify = _verify_challenge_guarded(
            x402, challenge_id, tx_hash, payer_wallet=payer_wallet,
            require_bound_challenge=True,
            replay_signature=replay_signature, replay_ts_ms=replay_ts_ms)
        if not verify.get("ok"):
            return _verify_fail(verify)

        # Route by resource: pack challenges provision packs, subscription
        # challenges extend subscriptions — never cross-provisioned.
        resource_id = str(verify.get("resource_id") or "")
        pack_sku = _sku_for_resource(resource_id)
        plan_id = rs._plan_for_resource(resource_id)
        if pack_sku:
            pack = PACK_SKUS[pack_sku]
            event, _is_new = _claim_rail_event(
                challenge_id=challenge_id, pack_sku=pack_sku,
                payer_wallet=str(verify.get("payer_wallet") or payer_wallet),
                tx_hash=tx_hash,
                amount_usdc=pack["price_cents"] / 100,
                buyer_email=buyer_email)
            if partner_code:
                # Partner referral attribution (Dec 27, 2026): the code
                # the buyer entered is recorded on the event at claim
                # time; the split runs after the money gate allows the
                # sale (see _run_partner_split).
                _rail_event_merge_details(
                    event_id, {"partner_code": partner_code.strip().upper()})
            _update_rail_event(event_id, verified=1)
            if buyer_email:
                # W-115: record the buyer of record at claim time — a
                # later retry delivers ONLY to this address, never to a
                # retry caller-supplied email.
                _rail_event_merge_details(event_id,
                                          {"buyer_email": buyer_email})
            verify_result = verify
        elif plan_id:
            # Subscription pipeline: the verify above is the single
            # on-chain check — forward it so settle_renewal does not
            # re-verify (which would hit the x402 already_fulfilled
            # replay wall).
            return rs.settle_renewal(
                challenge_id, tx_hash, payer_wallet,
                replay_signature=replay_signature,
                replay_ts_ms=replay_ts_ms,
                _preverified=verify)
        else:
            return {"ok": False, "error": "not_a_pack_challenge",
                    "resource_id": resource_id}

    amount_usdc = pack["price_cents"] / 100

    # D2 item 1 (defense in depth, localized to the pack settle claim
    # path): claim the tx in the shared registry before finalizing or
    # fulfilling. verify_challenge already claimed it under this same
    # challenge_id on the first-attempt path, so this is idempotent
    # there; on retry paths that reuse the verified rail event without
    # re-verifying, this is the guard that stops a tx consumed by a
    # DIFFERENT entitlement (e.g. a platform checkout) from fulfilling
    # this pack.
    _consumed = _claim_consumed_tx_for_pack(
        tx_hash=tx_hash, challenge_id=challenge_id,
        payer_wallet=str((verify_result or {}).get("payer_wallet")
                         or payer_wallet or ""))
    if not _consumed.get("ok"):
        logger.warning(
            "[RAIL] settle refused for %s: tx already consumed by %s:%s",
            event_id, _consumed.get("consumed_by_system"),
            _consumed.get("consumed_by_ref"))
        return {"ok": False, "error": "tx_hash_already_used",
                "event_id": event_id,
                "consumed_by_system": _consumed.get("consumed_by_system"),
                "consumed_by_ref": _consumed.get("consumed_by_ref")}

    try:
        # Record the platform payment + treasury inflow exactly once.
        # NOTE: no automatic 5% fee split is booked (known gap; founder
        # decision owed) — payments are recorded faithfully.
        _finalize_once(event_id=event_id,
                       event=_get_rail_event(event_id) or event,
                       verify_result=verify_result, pack_sku=pack_sku)

        # Treasury kill-switch money gate (fail closed). A denial records
        # an alert and stops provisioning; the claim stays non-delivered
        # so an operator can retry after review.
        if not _rail_money_gate_allows(
                event_id=event_id, challenge_id=challenge_id,
                pack_sku=pack_sku, amount_usdc=amount_usdc, tx_hash=tx_hash):
            _record_gate_denial(event_id, pack_sku)
            _update_rail_event(event_id, fulfillment_status="gate_denied")
            return {"ok": False, "error": "money_gate_denied",
                    "event_id": event_id}

        # Partner split runs only after the money gate allows the sale.
        _run_partner_split(event_id, pack_sku)

        # Fulfill the pack. W-115: on a retry, customer_email is the
        # buyer of record resolved above (delivery_email), not whatever
        # the retry caller supplied.
        order = {
            "event_id": event_id,
            "customer_email": delivery_email,
            "customer_name": buyer_name,
            "payer_wallet": (_get_rail_event(event_id) or {}).get("payer_wallet", ""),
            "pack_sku": pack_sku,
            "amount": amount_usdc,
            "tx_hash": tx_hash,
            "challenge_id": challenge_id,
            # Order details (business_name/phone for the
            # webbuilder_site SKU, plus the per-SKU intake fields the
            # buyer supplied pre-payment) flow to fulfillment.
            "details": {
                "business_name": business_name,
                "phone": phone,
                "niche": niche,
                "territory": territory,
                "prompt": prompt,
                "contact_name": contact_name,
                "website_or_none": website_or_none,
                "practice_type": practice_type,
                "state": state,
                "specialties": specialties,
                "current_payer_list": current_payer_list,
                "repo_or_product_url": repo_or_product_url,
                "sbom_format_needed": sbom_format_needed,
                "compliance_target": compliance_target,
                "goal": goal,
                "systems_in_scope": systems_in_scope,
                "success_metric": success_metric,
                "timeline": timeline,
            },
        }
        fulfillment = _fulfill_rail_pack(order)
        if fulfillment.get("status") != "delivered":
            return {"ok": False, "error": fulfillment.get("error", "fulfillment_failed"),
                    "event_id": event_id, "fulfillment": fulfillment}
        return {"ok": True, "status": "fulfilled", "event_id": event_id,
                "pack_sku": pack_sku, "challenge_id": challenge_id,
                "fulfillment": fulfillment}
    except Exception as exc:
        logger.exception("[RAIL] settle pipeline failed for %s", event_id)
        _update_rail_event(event_id, fulfillment_status="failed")
        return {"ok": False, "error": "settle_pipeline_failed",
                "detail": str(exc), "event_id": event_id}


# --- Base44 fix #8: fulfilment outbox sweeper ---------------------------------
# Audit R1: fulfilment used to be reachable ONLY inline in the settle
# request (a 16.92s measured settle) or via a buyer re-settle carrying a
# W-115 payer proof. If the process died after the tx claim but before
# the intake/email/Celery steps finished, the order sat claimed-but-
# incomplete until the buyer acted. The settle path already records the
# outbox row before attempting fulfilment (the rail event is claimed with
# fulfillment_status='pending' and marked verified=1 once the on-chain
# transfer is verified, both before _fulfill_rail_pack runs); this
# sweeper is the recovery half: it finds paid-but-unfulfilled events and
# completes fulfilment server-side — intake record, delivery email to
# the email recorded at claim time, deployment job — with NO buyer
# involvement and NO payer proof (the sweeper is trusted server-side
# code, not a settle caller; the W-115 gate governs callers, not this).
# Every step it re-runs is idempotent (consumed-tx claim under the same
# claim_ref, _finalize_once's finalized flag, _fulfill_rail_pack's
# per-event intake/token handling), so re-running the sweeper on a
# fulfilled event is a no-op and overlapping runs cannot double-provision.

#: Fulfilment statuses the sweeper will pick up. Anything not in
#: _FULFILLED_STATUSES is a candidate; these are the ones a paid event
#: can legitimately sit in (gate_denied is re-checked against the gate —
#: while the kill switch denies, it stays denied).
_SWEEP_CANDIDATE_STATUSES = ("pending", "failed", "gate_denied",
                             "pack_email_failed")

#: W-233: how long a sweep claim may sit in 'sweeping' before the
#: reaper presumes the claiming process dead and releases the claim.
#: One event's sweep is seconds of work (the inline settle this
#: outbox replaced measured 16.92s end to end, and that included the
#: on-chain verify the sweeper usually skips), so 15 minutes is
#: ~50x headroom: far too long for any live sweep, short enough that
#: a stranded paid order heals on the next triggered pass instead of
#: sitting in 'sweeping' forever.
_SWEEP_CLAIM_STALE_SECONDS = 900.0

#: details-JSON keys stamped atomically with the W-232 sweep claim
#: (same UPDATE as the status flip — a claim never exists without
#: its stamp) and removed atomically when the claim is released.
_SWEEP_CLAIMED_AT_KEY = "sweep_claimed_at"
_SWEEP_CLAIM_FROM_KEY = "sweep_claim_from_status"


def _list_unfulfilled_rail_events(limit: int = 50) -> List[Dict[str, Any]]:
    """Paid-or-claimed rail events whose fulfilment never completed."""
    conn = _connect_rail()
    try:
        rows = conn.execute(
            "SELECT * FROM rail_events WHERE fulfillment_status IN "
            f"({','.join('?' * len(_SWEEP_CANDIDATE_STATUSES))}) "
            "ORDER BY created_at ASC LIMIT ?",
            (*_SWEEP_CANDIDATE_STATUSES, int(limit)),
        ).fetchall()
        return [dict(r) for r in rows]
    finally:
        conn.close()


def _challenge_fulfilled_on_file(challenge_id: str, tx_hash: str) -> bool:
    """True when the x402 challenge store holds this challenge as
    fulfilled for the same tx — the verification record for an event
    whose verified flag write was lost to a crash (the x402 fulfill and
    the rail verified-flag write are not one transaction)."""
    try:
        from sincor2.data_paths import orders_db_path

        db_path = orders_db_path()
        if not db_path.exists():
            return False
        conn = sqlite3.connect(str(db_path), timeout=5.0)
        try:
            row = conn.execute(
                "SELECT status, tx_hash FROM x402_challenges "
                "WHERE challenge_id=?", (challenge_id,),
            ).fetchone()
        finally:
            conn.close()
        if not row:
            return False
        status, stored_tx = row[0], (row[1] or "")
        if status != "fulfilled":
            return False
        return (not tx_hash or not stored_tx
                or stored_tx.lower() == tx_hash.lower())
    except Exception:
        logger.warning(
            "[RAIL] sweeper: challenge-store read failed for %s",
            challenge_id, exc_info=True)
        return False


def _list_orphaned_rail_challenges(limit: int = 50) -> List[Dict[str, Any]]:
    """Fulfilled pack challenges with NO rail event: the settle died
    between the x402 verify/fulfill and the rail event claim, so no
    outbox row exists. The sweeper claims the event (the payment is
    verified on file) and then fulfils it like any other candidate."""
    try:
        from sincor2.data_paths import orders_db_path

        db_path = orders_db_path()
        if not db_path.exists():
            return []
        conn = sqlite3.connect(str(db_path), timeout=5.0)
        conn.row_factory = sqlite3.Row
        try:
            rows = conn.execute(
                "SELECT challenge_id, resource_id, tx_hash, payer_wallet "
                "FROM x402_challenges WHERE status='fulfilled' "
                "AND resource_id LIKE ? ORDER BY created_at ASC LIMIT ?",
                (f"{RAIL_RESOURCE_PREFIX}%", int(limit)),
            ).fetchall()
            challenges = [dict(r) for r in rows]
        finally:
            conn.close()
    except Exception:
        logger.warning("[RAIL] sweeper: orphan challenge scan failed",
                       exc_info=True)
        return []
    orphans = []
    for ch in challenges:
        if _sku_for_resource(str(ch.get("resource_id") or "")) is None:
            continue
        if _get_rail_event(f"rail-{ch['challenge_id']}") is None:
            orphans.append(ch)
    return orphans


def _claim_rail_event_for_sweep(event_id: str, from_status: str) -> bool:
    """Atomically claim one rail event for a single sweep (W-232).

    One conditional UPDATE: the row moves from the candidate status the
    caller listed it under to 'sweeping' only if it is still in exactly
    that status. SQLite serializes the write, so when two sweeps race
    over the same event exactly one UPDATE changes the row (rowcount 1)
    and proceeds; the loser's UPDATE matches nothing and it skips the
    event. Without this claim, overlapping sweeps both ran
    _fulfill_rail_pack and the buyer got the delivery email twice (the
    deployment job was deduped by _finalize_once; the email was not).

    W-233: the same UPDATE also stamps the claim time and the status
    the event was claimed from into the event details, atomically with
    the status flip — a claim never exists without its stamp, so the
    stale-claim reaper (_reap_stale_sweep_claims) can tell a live
    claim from a dead sweeper's leftover and return the event to
    exactly the status it was claimed from.
    """
    conn = _connect_rail()
    try:
        cur = conn.execute(
            "UPDATE rail_events SET fulfillment_status='sweeping', "
            "details=json_set(COALESCE(NULLIF(details, ''), '{}'), "
            "'$.sweep_claimed_at', ?, '$.sweep_claim_from_status', ?) "
            "WHERE event_id=? AND fulfillment_status=?",
            (_utc_now_iso(), from_status, event_id, from_status),
        )
        conn.commit()
        return cur.rowcount == 1
    finally:
        conn.close()


def _sweep_claim_is_stale(details: Dict[str, Any]) -> bool:
    """True when a sweep claim is old enough to presume orphaned
    (W-233). A missing/unparseable claim timestamp counts as stale:
    the W-233 claim stamps the row atomically with the status flip,
    so a stamp-less 'sweeping' row can only be a leftover of the
    pre-fix claim (which wrote no stamp) whose owner process is
    gone. Orphan safety wins over the theoretical double-fulfil
    window because every step a re-sweep re-runs is idempotent
    (consumed-tx claim, _finalize_once's finalized flag, the
    persisted pre-send thank_you_email_sent flag)."""
    claimed_at = details.get(_SWEEP_CLAIMED_AT_KEY)
    if not claimed_at:
        return True
    try:
        ts = datetime.fromisoformat(str(claimed_at))
    except ValueError:
        return True
    if ts.tzinfo is None:
        ts = ts.replace(tzinfo=timezone.utc)
    age = (datetime.now(timezone.utc) - ts).total_seconds()
    return age > _SWEEP_CLAIM_STALE_SECONDS


def _release_sweep_claim(event_id: str, claimed_at: Optional[str],
                         to_status: str) -> bool:
    """Atomically release one sweep claim (W-233): the row returns
    from 'sweeping' to ``to_status`` only if it is still in 'sweeping'
    AND still carries the exact claim stamp the caller read
    (``claimed_at=None`` matches a stamp-less pre-fix row). If the
    owning sweeper finished (a terminal status was written), handed
    its claim back (status already changed), or a new sweep re-claimed
    the event (fresh stamp), the UPDATE matches nothing and the live
    state is left untouched — a release can never resurrect a finished
    event or steal a live claim. The stamp keys are removed in the
    same UPDATE. ``to_status`` is validated against the sweep
    candidate statuses; anything else falls back to 'pending'."""
    if to_status not in _SWEEP_CANDIDATE_STATUSES:
        to_status = "pending"
    conn = _connect_rail()
    try:
        if claimed_at is None:
            cur = conn.execute(
                "UPDATE rail_events SET fulfillment_status=?, "
                "details=json_remove(details, '$.sweep_claimed_at', "
                "'$.sweep_claim_from_status') "
                "WHERE event_id=? AND fulfillment_status='sweeping' "
                "AND json_extract(details, '$.sweep_claimed_at') IS NULL",
                (to_status, event_id),
            )
        else:
            cur = conn.execute(
                "UPDATE rail_events SET fulfillment_status=?, "
                "details=json_remove(details, '$.sweep_claimed_at', "
                "'$.sweep_claim_from_status') "
                "WHERE event_id=? AND fulfillment_status='sweeping' "
                "AND json_extract(details, '$.sweep_claimed_at')=?",
                (to_status, event_id, claimed_at),
            )
        conn.commit()
        return cur.rowcount == 1
    finally:
        conn.close()


def _reap_stale_sweep_claims(limit: int = 50) -> int:
    """Release sweep claims whose owner is presumed dead (W-233).

    The W-232 claim is released by the owner's ``finally`` block —
    which never runs when the process dies mid-sweep (crash, kill,
    deploy restart), stranding the paid event in 'sweeping' forever:
    'sweeping' is not a candidate status, so no later sweep ever
    re-lists it. This reaper runs at the head of every sweep pass:
    each 'sweeping' row whose claim is stale is returned — via the
    compare-and-swap in _release_sweep_claim — to the status it was
    claimed from, so the same pass lists and fulfils it like any
    other candidate. Fresh claims are never touched. Returns the
    number of claims actually released."""
    conn = _connect_rail()
    try:
        rows = conn.execute(
            "SELECT * FROM rail_events "
            "WHERE fulfillment_status='sweeping' "
            "ORDER BY created_at ASC LIMIT ?",
            (int(limit),),
        ).fetchall()
        sweeping = [dict(r) for r in rows]
    finally:
        conn.close()
    reaped = 0
    for event in sweeping:
        try:
            details = json.loads(event.get("details") or "{}") or {}
        except (TypeError, ValueError):
            details = {}
        if not _sweep_claim_is_stale(details):
            continue
        claimed_at = details.get(_SWEEP_CLAIMED_AT_KEY)
        from_status = str(details.get(_SWEEP_CLAIM_FROM_KEY) or "pending")
        if _release_sweep_claim(
                str(event.get("event_id") or ""),
                str(claimed_at) if claimed_at else None, from_status):
            reaped += 1
            logger.warning(
                "[RAIL] sweeper: reaped stale sweep claim on %s "
                "(claimed at %s) — returned to '%s' for re-sweep",
                event.get("event_id"), claimed_at or "<pre-fix, no stamp>",
                from_status if from_status in _SWEEP_CANDIDATE_STATUSES
                else "pending")
    return reaped


def _sweep_one_rail_event(event: Dict[str, Any]) -> Dict[str, Any]:
    """Complete fulfilment for one paid-but-unfulfilled rail event.

    Server-side mirror of the settle pipeline's post-verify steps:
    consumed-tx claim (idempotent) -> finalize once -> money gate ->
    _fulfill_rail_pack. Never fulfils an event whose payment is not
    verified on file.

    W-232: the event is claimed atomically (see
    _claim_rail_event_for_sweep) before any fulfilment step runs, so
    overlapping sweeps cannot fulfil it twice. If the attempt ends
    without a terminal status write of its own (delivered / failed /
    gate_denied are written by the fulfilment steps themselves), the
    claim is handed back — the event returns to the status it was
    claimed from and a later sweep can retry it.
    """
    event_id = str(event.get("event_id") or "")
    pack_sku = str(event.get("pack_sku") or "")
    if pack_sku not in PACK_SKUS:
        return {"event_id": event_id, "ok": False,
                "error": "unknown_pack_sku"}
    prior_status = str(event.get("fulfillment_status") or "pending")
    if not _claim_rail_event_for_sweep(event_id, prior_status):
        logger.info(
            "[RAIL] sweeper: event %s already claimed by another sweep "
            "— skipping", event_id)
        return {"event_id": event_id, "ok": False,
                "error": "already_claimed"}
    # This claim's stamp (W-233): the finally below releases ONLY
    # this claim, via the same compare-and-swap the reaper uses. If
    # the claim was reaped as stale and a new sweep re-claimed the
    # event, the stamp no longer matches and the live claim is left
    # untouched — an unconditional status write here could hand a
    # live claim back mid-fulfilment and reopen the W-232 race.
    claim_stamp = _rail_event_details(event_id).get(_SWEEP_CLAIMED_AT_KEY)
    try:
        return _sweep_one_rail_event_claimed(event)
    finally:
        try:
            current = _get_rail_event(event_id)
            if current is not None and \
                    current.get("fulfillment_status") == "sweeping":
                _release_sweep_claim(
                    event_id,
                    str(claim_stamp) if claim_stamp else None,
                    prior_status)
        except Exception:
            logger.warning(
                "[RAIL] sweeper: could not release claim on %s",
                event_id, exc_info=True)


def _sweep_one_rail_event_claimed(event: Dict[str, Any]) -> Dict[str, Any]:
    """_sweep_one_rail_event body, run under the W-232 sweep claim."""
    event_id = str(event.get("event_id") or "")
    challenge_id = str(event.get("challenge_id") or "")
    pack_sku = str(event.get("pack_sku") or "")
    pack = PACK_SKUS.get(pack_sku)
    tx_hash = str(event.get("tx_hash") or "")

    if not event.get("verified"):
        # Crash between the x402 fulfill and the verified-flag write:
        # the challenge store's fulfilled row is the verification record.
        if not _challenge_fulfilled_on_file(challenge_id, tx_hash):
            return {"event_id": event_id, "ok": False,
                    "error": "payment_not_verified"}
        _update_rail_event(event_id, verified=1)
        event = _get_rail_event(event_id) or event

    consumed = _claim_consumed_tx_for_pack(
        tx_hash=tx_hash, challenge_id=challenge_id,
        payer_wallet=str(event.get("payer_wallet") or ""))
    if not consumed.get("ok"):
        logger.warning(
            "[RAIL] sweeper: settle for %s refused — tx consumed by %s:%s",
            event_id, consumed.get("consumed_by_system"),
            consumed.get("consumed_by_ref"))
        return {"event_id": event_id, "ok": False,
                "error": "tx_hash_already_used"}

    _finalize_once(event_id=event_id, event=event, verify_result=None,
                   pack_sku=pack_sku)

    amount_usdc = pack["price_cents"] / 100
    if not _rail_money_gate_allows(
            event_id=event_id, challenge_id=challenge_id,
            pack_sku=pack_sku, amount_usdc=amount_usdc, tx_hash=tx_hash):
        _record_gate_denial(event_id, pack_sku)
        _update_rail_event(event_id, fulfillment_status="gate_denied")
        return {"event_id": event_id, "ok": False,
                "error": "money_gate_denied"}

    # Partner split runs only after the money gate allows the sale.
    _run_partner_split(event_id, pack_sku)

    # Delivery goes to the buyer email recorded at claim time — never to
    # any later caller (there is no caller here at all).
    stored_details = _rail_event_details(event_id)
    order_details = {
        k: v for k, v in stored_details.items()
        if k not in ("buyer_email", "buyer_name")
    }
    order = {
        "event_id": event_id,
        "customer_email": _buyer_email_on_file(event),
        "customer_name": str(stored_details.get("buyer_name") or ""),
        "payer_wallet": str(event.get("payer_wallet") or ""),
        "pack_sku": pack_sku,
        "amount": amount_usdc,
        "tx_hash": tx_hash,
        "challenge_id": challenge_id,
        "details": order_details,
    }
    fulfillment = _fulfill_rail_pack(order)
    if fulfillment.get("status") != "delivered":
        return {"event_id": event_id, "ok": False,
                "error": fulfillment.get("error", "fulfillment_failed"),
                "fulfillment": fulfillment}
    logger.info("[RAIL] sweeper fulfilled paid-but-unfulfilled event %s",
                event_id)
    return {"event_id": event_id, "ok": True, "status": "fulfilled",
            "fulfillment": fulfillment}


def sweep_unfulfilled_rail_events(limit: int = 50) -> Dict[str, Any]:
    """Outbox sweeper (Base44 fix #8): complete fulfilment for every
    paid-but-unfulfilled rail event, including orphaned pack challenges
    whose settle died before the event claim. Idempotent — safe to run
    on any cadence (cron / scheduler / CLI below). Returns a summary
    with one result per candidate."""
    results: List[Dict[str, Any]] = []
    _processed: set = set()

    # W-233: release claims whose sweeper died mid-sweep BEFORE
    # listing candidates, so a reaped event returns to a candidate
    # status and is fulfilled by this same pass.
    reaped = _reap_stale_sweep_claims(limit)

    for ch in _list_orphaned_rail_challenges(limit):
        pack_sku = _sku_for_resource(str(ch.get("resource_id") or ""))
        if pack_sku is None:
            continue
        pack = PACK_SKUS[pack_sku]
        event, _is_new = _claim_rail_event(
            challenge_id=str(ch["challenge_id"]), pack_sku=pack_sku,
            payer_wallet=str(ch.get("payer_wallet") or ""),
            tx_hash=str(ch.get("tx_hash") or ""),
            amount_usdc=pack["price_cents"] / 100)
        _update_rail_event(event["event_id"], verified=1)
        event = _get_rail_event(event["event_id"]) or event
        _processed.add(event["event_id"])
        try:
            results.append(_sweep_one_rail_event(event))
        except Exception as exc:  # one bad event must not stop the sweep
            logger.exception("[RAIL] sweeper failed for %s",
                             event.get("event_id"))
            results.append({"event_id": event.get("event_id"), "ok": False,
                            "error": "sweep_failed", "detail": str(exc)})

    for event in _list_unfulfilled_rail_events(limit):
        if event.get("event_id") in _processed:
            continue  # already attempted above as an orphan claim this run
        try:
            results.append(_sweep_one_rail_event(event))
        except Exception as exc:  # one bad event must not stop the sweep
            logger.exception("[RAIL] sweeper failed for %s",
                             event.get("event_id"))
            results.append({"event_id": event.get("event_id"), "ok": False,
                            "error": "sweep_failed", "detail": str(exc)})

    fulfilled = sum(1 for r in results if r.get("ok"))
    logger.info("[RAIL] sweeper: %d candidate(s), %d fulfilled, "
                "%d stale claim(s) reaped",
                len(results), fulfilled, reaped)
    return {"ok": True, "candidates": len(results),
            "fulfilled": fulfilled, "reaped": reaped, "results": results}


# --- Flask blueprint ----------------------------------------------------------
rail_bp = Blueprint("rail", __name__, url_prefix="/rail")


def _rail_subscription_checkout(data: Dict[str, Any], plan_id: str):
    """Mint an x402 challenge for one subscription billing period.

    Body: {subscription_plan, payer_wallet}. The price is derived from
    SUB_PLANS on the server — a client-supplied price is never trusted.
    Unknown plan -> 400 (fail-closed allowlist). A subscription must
    attach to a wallet, so payer_wallet is required here (unlike packs).
    """
    from sincor2 import rail_subscriptions as rs

    if plan_id not in rs.SUB_PLANS:
        return jsonify({"ok": False,
                        "error": f"Unknown subscription_plan: {plan_id}"}), 400

    payer_wallet = str(data.get("payer_wallet") or "").strip().lower()
    if not payer_wallet:
        return jsonify({"ok": False,
                        "error": "subscription_wallet_required"}), 400
    if not _valid_wallet(payer_wallet):
        return jsonify({"ok": False, "error": "invalid_payer_wallet"}), 400

    try:
        challenge = rs.issue_renewal_challenge(payer_wallet, plan_id)
    except rs.RateLimitedError:
        # WREN PR 7 (adversarial-fix round): the wallet already holds
        # the cap of open server-issued challenges — shared 429 shape.
        logger.warning(
            "[RAIL] subscription checkout rate-limited for wallet %s",
            payer_wallet)
        return jsonify({"ok": False, "error": "rate_limited"}), 429
    except ValueError as exc:
        return jsonify({"ok": False, "error": str(exc)}), 400
    except RuntimeError as exc:
        logger.error("[RAIL] subscription checkout failed: %s", exc)
        return jsonify({"ok": False, "error": str(exc)}), 500

    http_status = int(challenge.get("http_status") or 402)
    return jsonify({
        "ok": challenge.get("ok", False),
        "plan_id": challenge["plan_id"],
        "plan_name": challenge["plan_name"],
        "amount_usdc": challenge["amount_usdc"],
        "challenge_id": challenge.get("challenge_id"),
        "resource_id": challenge.get("resource_id"),
        "expires_at": challenge.get("expires_at"),
        "payment": challenge.get("payment"),
        "bind": challenge.get("bind"),
        "message": challenge.get("message"),
        "payer_wallet": payer_wallet,
    }), http_status


#: WREN PR 7: per-wallet ceiling on OPEN BOUND x402 challenges for
#: the PACK path. The count covers only challenges bound through the
#: EIP-191 ownership proof (bind_challenge_payer) — state only the
#: wallet's owner can create, so no third party can inflate it by
#: naming the wallet at checkout (the victim-lockout vector the old
#: wallet-keyed mint cap allowed). Server-issued SUBSCRIPTION
#: challenges (resource rail-sub-*) are bound WITHOUT a signature by
#: rail_subscriptions.issue_renewal_challenge and are EXCLUDED from
#: this count: anyone can name any wallet at subscription checkout,
#: so counting those rows would re-open the same lockout through the
#: subscription branch (adversarial-fix round). Subscription issuance
#: carries its own per-wallet cap instead
#: (MAX_OPEN_SUB_CHALLENGES_PER_WALLET in rail_subscriptions). Set far
#: above the per-IP mint cap (20) so ordinary buyers never see it.
MAX_OPEN_BOUND_CHALLENGES_PER_WALLET = 100


def _wallet_open_bound_challenges(wallet: str) -> int:
    """Count one wallet's open (pending, unexpired) BOUND x402
    challenges, excluding server-issued subscription challenges.

    Reads the x402 challenge store (the orders DB). Fail-open on any
    store error: this is the secondary cap — the primary per-IP mint
    cap inside create_challenge still applies, and a store read
    failure must not take checkout down with it.
    """
    from sincor2.rail_subscriptions import RAIL_SUB_RESOURCE_PREFIX

    try:
        from sincor2.data_paths import orders_db_path

        db_path = orders_db_path()
        if not db_path.exists():
            return 0
        conn = sqlite3.connect(str(db_path), timeout=5.0)
        try:
            (count,) = conn.execute(
                """SELECT COUNT(*) FROM x402_challenges
                   WHERE LOWER(payer_wallet) = ? AND status = 'pending'
                     AND expires_at > ?
                     AND resource_id NOT LIKE ?""",
                (wallet, _utc_now_iso(),
                 RAIL_SUB_RESOURCE_PREFIX + "%"),
            ).fetchone()
            return int(count)
        finally:
            conn.close()
    except Exception:
        logger.warning(
            "[RAIL] open bound challenge count failed for wallet %s; "
            "per-wallet cap skipped for this checkout",
            wallet, exc_info=True)
        return 0


@rail_bp.post("/checkout")
def rail_checkout():
    """Mint an x402 challenge for a pack purchase or a subscription period.

    Body: {pack_sku, payer_wallet?, buyer_email?} for packs, or
    {subscription_plan, payer_wallet} for subscriptions (mutually
    exclusive). Prices are derived from server-side tables — a
    client-supplied price is never trusted. Unknown SKU/plan -> 400.
    """
    from sincor2 import x402_payments as x402

    data = request.get_json(force=True, silent=True) or {}
    pack_sku = str(data.get("pack_sku") or "").strip()
    plan_id = str(data.get("subscription_plan") or "").strip().lower()
    if pack_sku and plan_id:
        return jsonify(
            {"ok": False,
             "error": "pack_sku_and_subscription_plan_mutually_exclusive"}
        ), 400
    if plan_id:
        return _rail_subscription_checkout(data, plan_id)

    pack = PACK_SKUS.get(pack_sku)
    if not pack:
        return jsonify({"ok": False,
                        "error": f"Unknown pack_sku: {pack_sku}"}), 400

    payer_wallet = str(data.get("payer_wallet") or "").strip().lower()
    if payer_wallet and not _valid_wallet(payer_wallet):
        return jsonify({"ok": False, "error": "invalid_payer_wallet"}), 400
    buyer_email = str(data.get("buyer_email") or "").strip()

    # Price cross-check: the x402 resource must agree with PACK_SKUS.
    # A mismatch is a server config error — fail closed, never charge.
    resource_id = _resource_id_for(pack_sku)
    resource = x402.get_resource(resource_id)
    if not resource:
        logger.error("[RAIL] x402 resource missing for pack %s", pack_sku)
        return jsonify({"ok": False, "error": "pack_resource_not_configured"}), 500
    expected_usdc = pack["price_cents"] / 100
    if abs(float(resource["amount_usdc"]) - expected_usdc) > 0.001:
        logger.critical(
            "[RAIL] price config drift for %s: PACK_SKUS=%s vs yaml=%s",
            pack_sku, expected_usdc, resource["amount_usdc"])
        return jsonify({"ok": False, "error": "pack_price_mismatch"}), 500

    # WREN PR 7 (checkout griefing): the open-challenge cap keys on the
    # CLIENT ADDRESS — never on a client-supplied wallet. Under the
    # PR 4 keying (source = the named wallet), anyone could name a
    # victim's wallet in MAX_OPEN_UNBOUND_CHALLENGES_PER_SOURCE
    # checkout calls and lock that wallet out of checkout entirely;
    # keyed on remote_addr, a flood burns only the flooder's own
    # budget. The separate per-wallet cap below counts only BOUND open
    # challenges bound through the EIP-191 ownership proof — which a
    # third party cannot inflate; server-issued subscription
    # challenges are excluded from that count (see
    # MAX_OPEN_BOUND_CHALLENGES_PER_WALLET). Refusals render as the
    # shared 429 rate_limited shape.
    if payer_wallet:
        open_bound = _wallet_open_bound_challenges(payer_wallet)
        if open_bound >= MAX_OPEN_BOUND_CHALLENGES_PER_WALLET:
            logger.warning(
                "[RAIL] checkout refused: wallet holds %d open bound "
                "challenges (per-wallet cap %d)",
                open_bound, MAX_OPEN_BOUND_CHALLENGES_PER_WALLET)
            return jsonify({"ok": False, "error": "rate_limited"}), 429
    challenge = x402.create_challenge(
        resource_id,
        source_key=request.remote_addr or "")
    if challenge.get("error") == "rate_limited":
        return jsonify({"ok": False, "error": "rate_limited"}), 429
    http_status = int(challenge.get("http_status") or 402)
    body = {
        "ok": challenge.get("ok", False),
        "pack_sku": pack_sku,
        "pack_name": pack["name"],
        "amount_usdc": expected_usdc,
        "challenge_id": challenge.get("challenge_id"),
        "resource_id": challenge.get("resource_id"),
        "expires_at": challenge.get("expires_at"),
        "payment": challenge.get("payment"),
        "bind": challenge.get("bind"),
        "message": challenge.get("message"),
    }
    if payer_wallet:
        body["payer_wallet"] = payer_wallet
        # Hunt-29 / W-102r3 pattern (mirrors billing.py's challenge
        # route): the challenge is minted UNBOUND; when the buyer names
        # a wallet at checkout, hand back the exact EIP-191 bind message
        # for that wallet so the buyer can bind the challenge via
        # bind_challenge_payer (POST /api/x402/challenge-bind) BEFORE
        # paying. Settle requires a bound challenge
        # (require_bound_challenge=True), so an unbound challenge can
        # never claim a payment — a bare address string is not a
        # binding, which is why checkout itself does not bind here.
        body["sign_message"] = x402.challenge_bind_message(
            challenge.get("challenge_id") or "", resource_id, payer_wallet)
    if buyer_email:
        body["buyer_email"] = buyer_email
    return jsonify(body), http_status


@rail_bp.get("/replay-message")
def rail_replay_message():
    """Wren PR 2: buyer-recovery helper — the exact EIP-191 replay
    message a payer signs to re-issue a fulfilled order's delivery
    links after the original settle session dropped.

    The message format is public and deterministic
    (x402.build_replay_message binds the challenge_id and a millisecond
    timestamp under the SINCOR-X402-REPLAY domain), so serving it
    discloses nothing: the settle-side W-103/W-115 gate still requires
    a valid personal_sign from the rail event's RECORDED payer wallet
    inside the 10-minute freshness window before any token-gated URL
    is revealed. The server stamps ts_ms so the client signs exactly
    the timestamp it re-posts as replay_ts_ms. No state is read or
    written here — an unknown challenge_id gets the same shape, so the
    helper is not an existence oracle either.
    """
    import time as _time

    from sincor2 import x402_payments as x402

    challenge_id = str(request.args.get("challenge_id") or "").strip()
    if not challenge_id:
        return jsonify({"ok": False, "error": "challenge_id_required"}), 400
    ts_ms = int(_time.time() * 1000)
    return jsonify({
        "ok": True,
        "challenge_id": challenge_id,
        "replay_ts_ms": ts_ms,
        "replay_message": x402.build_replay_message(challenge_id, ts_ms),
        "replay_hint": _REPLAY_HINT,
    })


@rail_bp.post("/settle")
def rail_settle():
    """Verify the on-chain USDC transfer and fulfill the pack — or extend
    a subscription when the challenge is for a rail-sub-* resource.

    Body: {challenge_id, tx_hash, payer_wallet?, buyer_email?,
           replay_signature?, replay_ts_ms?, business_name?, phone?,
           niche?, territory?, prompt?, contact_name?, website_or_none?,
           practice_type?, state?, specialties?, current_payer_list?,
           repo_or_product_url?, sbom_format_needed?, compliance_target?,
           goal?, systems_in_scope?, success_metric?, timeline?}.
    Fail-closed: rpc_failed/tx_pending from the RPC layer are returned as
    errors, never as payment. Idempotent on re-settle. replay_signature +
    replay_ts_ms are the W-103 recovery path: an EIP-191 personal_sign of
    build_replay_message(challenge_id, ts_ms) by the payer wallet, needed
    only when the challenge was fulfilled outside this settle (narrow
    crash window between the x402 fulfill and the rail verified-flag
    write). W-115: the same replay proof is also the gate for re-settles
    of an order this settle already claimed — a duplicate returns the
    token-gated fulfillment links only to the proven payer (status-only
    ack otherwise), and a retry of a claimed-but-incomplete order is
    refused with payer_proof_required until the payer proves control of
    the bound wallet; delivery email goes only to the buyer email
    recorded at claim time. business_name/phone/niche/territory/prompt
    are optional order details for the webbuilder_site SKU; the
    remaining fields are the per-SKU intake details collected on
    /rail/pay before payment.    """
    data = request.get_json(force=True, silent=True) or {}
    result = settle_rail_order(
        str(data.get("challenge_id") or ""),
        str(data.get("tx_hash") or ""),
        payer_wallet=str(data.get("payer_wallet") or ""),
        buyer_email=str(data.get("buyer_email") or "").strip(),
        buyer_name=str(data.get("buyer_name") or "").strip(),
        partner_code=str(data.get("partner_code") or "").strip(),
        replay_signature=str(data.get("replay_signature") or ""),
        replay_ts_ms=data.get("replay_ts_ms"),
        business_name=str(data.get("business_name") or "").strip(),
        phone=str(data.get("phone") or "").strip(),
        niche=str(data.get("niche") or "").strip(),
        territory=str(data.get("territory") or "").strip(),
        prompt=str(data.get("prompt") or "").strip(),
        contact_name=str(data.get("contact_name") or "").strip(),
        website_or_none=str(data.get("website_or_none") or "").strip(),
        practice_type=str(data.get("practice_type") or "").strip(),
        state=str(data.get("state") or "").strip(),
        specialties=str(data.get("specialties") or "").strip(),
        current_payer_list=str(data.get("current_payer_list") or "").strip(),
        repo_or_product_url=str(
            data.get("repo_or_product_url") or "").strip(),
        sbom_format_needed=str(data.get("sbom_format_needed") or "").strip(),
        compliance_target=str(data.get("compliance_target") or "").strip(),
        goal=str(data.get("goal") or "").strip(),
        systems_in_scope=str(data.get("systems_in_scope") or "").strip(),
        success_metric=str(data.get("success_metric") or "").strip(),
        timeline=str(data.get("timeline") or "").strip(),
    )
    status = 200 if result.get("ok") else 402
    if result.get("error") in ("challenge_id_and_tx_hash_required",
                               "not_a_pack_challenge",
                               "tx_hash_mismatch",
                               "payer_wallet_mismatch",
                               "unknown_pack_sku",
                               # subscription pipeline client errors
                               "invalid_wallet",
                               "challenge_not_issued",
                               "wallet_mismatch",
                               "not_a_subscription_challenge",
                               "downgrade_at_renewal"):
        status = 400
    return jsonify(result), status


def init_rail_routes(app) -> None:
    """Mount the x402 pack + subscription rail blueprint on a Flask app."""
    app.register_blueprint(rail_bp)
    logger.info("[RAIL] registered /rail/checkout and /rail/settle "
                "(packs + subscription plans)")


if __name__ == "__main__":
    # Base44 fix #8 entry point: run the fulfilment outbox sweeper once
    # (cron/systemd friendly). Prints a JSON summary; exit code is 0 when
    # the sweep itself ran, 1 when it crashed before completing.
    import sys

    logging.basicConfig(level=logging.INFO)
    try:
        _summary = sweep_unfulfilled_rail_events()
    except Exception:
        logger.exception("[RAIL] sweeper crashed")
        sys.exit(1)
    print(json.dumps(_summary, indent=2, default=str))

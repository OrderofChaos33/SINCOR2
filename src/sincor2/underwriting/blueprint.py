"""Public underwriting HTTP surface. Additive. Does not replace /v1/kya.

Auth (outside review 2026-12-10, P5): the read/demo surface stays
public (health, demo funnel, plans gate, trust-stack document), but
every state-changing route and the settlement-receipt reads require an
admin credential — the same three the waitlist stats gate accepts:
admin session, admin JWT (sub == ADMIN_USERNAME and role == 'admin'),
or the X-Admin-Key header. Before this gate, anyone could register
agents, settle/revoke mandates, revoke agents and read receipts.
"""

from __future__ import annotations

import hmac
import logging
import os

from flask import Blueprint, jsonify, redirect, request, session

from sincor2.admin_api_key import check_admin_header_key

from sincor2.underwriting.engine import (
    AXM,
    CHAIN_ID,
    ERC8004_IDENTITY,
    TREASURY,
    UNDERWRITE_BPS,
    VERIFY_FEE_AXM,
    UnderwritingEngine,
)

logger = logging.getLogger("sincor.underwriting")

uw_bp = Blueprint("underwriting", __name__)
_engine = UnderwritingEngine()


def mount_underwriting(app) -> bool:
    names = getattr(app, "blueprints", {}) or {}
    if "underwriting" in names:
        return True
    app.register_blueprint(uw_bp)
    logger.info("Underwriting runtime mounted at /v1/agents and /v1/mandates")
    return True


def _err(msg: str, status: int = 400):
    return jsonify({"error": msg, "status": status}), status


def _ct_eq(a: str, b: str) -> bool:
    """Constant-time compare that never raises on non-ASCII input
    (compare_digest on str rejects non-ASCII; bytes accept all)."""
    return hmac.compare_digest(a.encode("utf-8"), b.encode("utf-8"))


def _is_admin_request() -> bool:
    """Mirror of the waitlist stats gate (mvp_app imports the
    blueprints, so its helpers cannot be imported here). Fail-closed."""
    admin_username = (os.environ.get("ADMIN_USERNAME") or "").strip()
    if session.get("is_admin") and admin_username:
        if _ct_eq(
            str(session.get("admin_username") or "").lower(), admin_username.lower()
        ):
            return True
    token = ""
    auth = request.headers.get("Authorization", "")
    if auth.startswith("Bearer "):
        token = auth[7:].strip()
    elif request.cookies:
        token = request.cookies.get("access_token", "")
    if token and admin_username:
        try:
            from flask_jwt_extended import decode_token

            decoded = decode_token(token)
            # Token-type check (re-check LOW-1, 2026-12-10): a refresh
            # token must never satisfy the admin gate, even if minted
            # with a role claim — only access tokens count. Falling
            # through (not returning False) keeps the X-Admin-Key
            # fallback available.
            if decoded.get("type") == "access" and decoded.get("role") == "admin" and _ct_eq(
                str(decoded.get("sub") or "").lower(), admin_username.lower()
            ):
                return True
        except Exception:
            pass
    if check_admin_header_key(request.headers.get("X-Admin-Key", "")):
        return True
    return False


_GATED_ENDPOINTS = frozenset(
    {
        "underwriting.register_agent",
        "underwriting.underwrite",
        "underwriting.settle",
        "underwriting.revoke_envelope",
        "underwriting.revoke_agent",
        "underwriting.get_receipt",
        "underwriting.list_receipts",
    }
)


def _path_is_gated(path: str) -> bool:
    # Normalize a trailing slash so slash variants of the exact-match
    # routes are gated by the gate itself, not only by Flask's
    # strict_slashes 404 (re-review LOW, 2026-12-10).
    norm = path.rstrip("/") or "/"
    if norm.startswith("/v1/mandates/") or norm.startswith("/v1/receipts"):
        return True
    if norm == "/v1/agents/register":
        return True
    if norm.startswith("/v1/agents/") and norm.endswith("/revoke"):
        return True
    return False


@uw_bp.before_request
def _underwriting_admin_gate():
    # Prefer endpoint identity (robust to path spelling); fall back to
    # the path match when routing has not resolved an endpoint.
    if request.endpoint is not None:
        gated = request.endpoint in _GATED_ENDPOINTS
    else:
        gated = _path_is_gated(request.path)
    if gated and not _is_admin_request():
        return _err("admin authentication required", 401)
    return None


@uw_bp.get("/v1/underwriting/health")
def health():
    return jsonify(
        {
            "ok": True,
            "product": "agent-underwriting-runtime",
            "chain_id": CHAIN_ID,
            "axm": AXM,
            "treasury": TREASURY,
            "erc8004_identity": ERC8004_IDENTITY,
            "verify_fee_axm": VERIFY_FEE_AXM,
            "underwrite_bps": UNDERWRITE_BPS,
            "jsonrpc": "POST /api/a2a method message/send — not GET /api/a2a/message/send",
        }
    )


@uw_bp.post("/v1/agents/register", strict_slashes=False)
def register_agent():
    body = request.get_json(silent=True) or {}
    try:
        rec = _engine.register_agent(body)
        return jsonify(rec), 201
    except ValueError as exc:
        return _err(str(exc), 400)


@uw_bp.post("/v1/mandates/underwrite", strict_slashes=False)
def underwrite():
    body = request.get_json(silent=True) or {}
    rec = _engine.underwrite(body)
    status = 200 if rec.get("decision") == "allow" else 403
    return jsonify(rec), status


@uw_bp.post("/v1/mandates/<envelope_id>/settle", strict_slashes=False)
def settle(envelope_id: str):
    body = request.get_json(silent=True) or {}
    try:
        rec = _engine.settle(envelope_id, body)
        return jsonify(rec), 201
    except KeyError:
        return _err("envelope not found", 404)
    except PermissionError as exc:
        return _err(str(exc), 403)
    except ValueError as exc:
        return _err(str(exc), 400)


@uw_bp.post("/v1/mandates/<envelope_id>/revoke", strict_slashes=False)
def revoke_envelope(envelope_id: str):
    body = request.get_json(silent=True) or {}
    mandate = _engine.store.find_one("underwrites", "envelope_id", envelope_id)
    legacy_mandate = _engine.store.find_one("mandates", "envelope_id", envelope_id)
    envelope = _engine.store.find_one("envelopes", "envelope_id", envelope_id)
    agent_id = str(
        (
            body.get("agent_id")
            or (mandate or {}).get("agent_id")
            or (legacy_mandate or {}).get("agent_id")
            or (envelope or {}).get("agent_id")
            or ""
        )
    )
    try:
        rec = _engine.revoke(agent_id, str(body.get("reason") or "revoke"))
        return jsonify(rec)
    except ValueError as exc:
        return _err(str(exc), 400)


@uw_bp.post("/v1/agents/<agent_id>/revoke", strict_slashes=False)
def revoke_agent(agent_id: str):
    body = request.get_json(silent=True) or {}
    rec = _engine.revoke(agent_id, str(body.get("reason") or "operator_revoke"))
    return jsonify(rec)


@uw_bp.get("/v1/receipts/<receipt_id>", strict_slashes=False)
def get_receipt(receipt_id: str):
    rec = _engine.receipt(receipt_id)
    if not rec:
        return _err("receipt not found", 404)
    return jsonify(rec)


@uw_bp.get("/v1/receipts", strict_slashes=False)
def list_receipts():
    return jsonify({"receipts": _engine.list_receipts()})


@uw_bp.get("/underwrite/demo")
def underwrite_demo():
    from sincor2.underwriting.runtime import boot
    from sincor2.underwriting.viewer import render_demo

    rt = boot()
    return render_demo(rt.store), 200, {"Content-Type": "text/html; charset=utf-8"}


@uw_bp.get("/underwrite/complete")
def underwrite_complete():
    """Demo completion → canon checkout. Human path is /buy (USDC fallback lives there)."""
    plan = (request.args.get("plan") or "starter").strip().lower()
    if plan not in {"starter", "professional", "enterprise"}:
        plan = "starter"
    session["underwrite_demo_complete"] = True
    return redirect(f"/buy?plan={plan}&src=underwrite_demo")


@uw_bp.get("/v1/plans/gate")
def plan_gate_status():
    from sincor2.plan_gate import allow

    plan = request.args.get("plan") or session.get("plan")
    feature = request.args.get("feature") or "starter_agents"
    gate = allow(plan, feature)
    return jsonify(gate.__dict__)


@uw_bp.get("/.well-known/trust-stack.json")
def trust_stack():
    return jsonify({
        "canonical": {
            "registration": "kya_registry",
            "reputation": "underwriting_score_engine",
            "credentials": "kya_erc8004",
            "settlement": "axm_x402",
            "public_badge": "agent_passport_genesis_nft",
        },
        "doc": "/docs/TRUST_STACK.md",
        "demo_to_checkout": "/underwrite/complete?plan=starter",
        "price_api": "https://getsincor.com/api/price/official",
    })

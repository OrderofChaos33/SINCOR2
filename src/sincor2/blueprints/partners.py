"""Partner-program signup portal: GET /partners + POST /api/partners/apply.

Public by design — this is the partner application form Jeremy Green
(Blockchain IQ) asked for on Dec 20, 2026 and that did not exist: he
asked for a partner-program link so he could register, and getsincor.com
had no page. Applications are deposited into Postgres (the
``partner_applications`` table, via sincor2.partner_applications) —
never into a local file, and never acknowledged unless the row landed:
when the store is unavailable the endpoint answers 503 rather than
pretending receipt.

Validation mirrors the waitlist posture: required fields and the same
email-format rule as ``sincor2.waitlist_system.WaitlistManager``.
A honeypot field (``sincor_hp``, rendered hidden) is the spam guard:
a submission with it filled gets the normal success response but is
never inserted — bots learn nothing. No email is sent from here, and
nothing about payments lives on this surface.
"""
from __future__ import annotations

import logging
import re

from flask import Blueprint, jsonify, redirect, render_template, request

from sincor2.partner_applications import get_partner_store

logger = logging.getLogger("sincor2.partners")

partners_bp = Blueprint("partners", __name__)

# Same email rule as waitlist_system.WaitlistManager.validate_email.
_EMAIL_RE = re.compile(r"^[a-zA-Z0-9._%+-]+@[a-zA-Z0-9.-]+\.[a-zA-Z]{2,}$")

REVIEW_MESSAGE = "Application received — we review within 3 business days."

_MAX_LEN = {
    "full_name": 200,
    "company": 200,
    "email": 320,
    "website": 500,
    "audience": 2000,
    "notes": 2000,
    "payout_email": 320,
    "wallet_address": 120,
}

_TRUTHY = {"1", "true", "yes", "on"}


def _truthy(data: dict, field: str) -> bool:
    value = data.get(field)
    if isinstance(value, bool):
        return value
    return str(value or "").strip().lower() in _TRUTHY


def _payload() -> dict:
    """Accept JSON or a plain form post; anything else reads as empty."""
    if request.is_json:
        data = request.get_json(silent=True)
        return data if isinstance(data, dict) else {}
    return request.form.to_dict()


def _clean(data: dict, field: str) -> str:
    value = data.get(field)
    if value is None:
        return ""
    return str(value).strip()[: _MAX_LEN[field]]


def _validate(data: dict):
    """Return (cleaned, errors). errors maps field -> message."""
    cleaned = {
        "full_name": _clean(data, "full_name"),
        "company": _clean(data, "company"),
        "email": _clean(data, "email").lower(),
        "website": _clean(data, "website") or None,
        "audience": _clean(data, "audience") or None,
        "notes": _clean(data, "notes") or None,
        "est_monthly_referrals": None,
    }
    errors = {}
    for field in ("full_name", "company", "email"):
        if not cleaned[field]:
            errors[field] = "required"
    if cleaned["email"] and not _EMAIL_RE.match(cleaned["email"]):
        errors["email"] = "invalid email format"
    raw_referrals = data.get("est_monthly_referrals")
    if raw_referrals is not None and str(raw_referrals).strip() != "":
        try:
            referrals = int(str(raw_referrals).strip())
            if referrals < 0:
                raise ValueError
            cleaned["est_monthly_referrals"] = referrals
        except (TypeError, ValueError):
            errors["est_monthly_referrals"] = "must be a non-negative whole number"
    return cleaned, errors


@partners_bp.get("/partners")
def partners_page():
    return render_template(
        "partners.html", received=request.args.get("received") == "1"
    )


@partners_bp.post("/api/partners/apply")
def partners_apply():
    data = _payload()
    wants_json = request.is_json or "application/json" in (
        request.headers.get("Accept") or ""
    )

    def _error(status, message, errors=None):
        if wants_json:
            body = {"success": False, "error": message}
            if errors:
                body["fields"] = errors
            return jsonify(body), status
        return (
            render_template(
                "partners.html",
                received=False,
                form_error=message,
                form_fields=data,
            ),
            status,
        )

    # Honeypot: a filled trap field means a bot. Answer exactly like a
    # success (JSON) or bounce to the confirmation state (form) — and
    # insert nothing.
    if str(data.get("sincor_hp") or "").strip():
        logger.info("[PARTNERS] Honeypot submission dropped")
        if wants_json:
            return jsonify({"success": True, "message": REVIEW_MESSAGE}), 200
        return redirect("/partners?received=1", code=303)

    cleaned, errors = _validate(data)
    if errors:
        return _error(400, "Please complete the required fields.", errors)

    store = get_partner_store()
    if store is None:
        logger.error("[PARTNERS] Application refused: no database store")
        return _error(
            503, "Applications are temporarily unavailable. Please try again later."
        )

    store.add_application(cleaned)
    # Register the application in the partner program (Dec 27, 2026):
    # this creates the partner record, issues the referral code, and
    # records the application + attestations in the append-only ledger.
    # Registration failure must never un-acknowledge an application
    # that already landed in the store — it is logged loudly instead,
    # and the admin import endpoint can backfill the registry.
    try:
        from sincor2 import partner_program

        payout_email = _clean(data, "payout_email").lower()
        if payout_email and not _EMAIL_RE.match(payout_email):
            payout_email = ""
        partner_program.register_application(
            application_id=None,
            email=cleaned["email"],
            full_name=cleaned["full_name"],
            company=cleaned["company"],
            payout_email=payout_email,
            wallet_address=_clean(data, "wallet_address"),
            terms_accepted=_truthy(data, "terms_accepted"),
            payouts_opt_in=_truthy(data, "payouts_opt_in"),
            sanctions_attested=_truthy(data, "sanctions_attested"),
            payout_cadence=(
                "monthly" if str(data.get("payout_cadence") or "")
                .strip().lower() == "monthly" else "instant"),
        )
    except Exception:
        logger.exception(
            "[PARTNERS] Program registration failed for %s", cleaned["email"])
    logger.info(
        "[PARTNERS] Application received from %s (%s)",
        cleaned["email"],
        cleaned["company"],
    )
    if wants_json:
        return jsonify({"success": True, "message": REVIEW_MESSAGE}), 200
    return redirect("/partners?received=1", code=303)

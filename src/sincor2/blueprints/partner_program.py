"""Partner program routes: public statement view + admin accountability.

Public:
  GET  /partners/statement            statement lookup form
  POST /partners/statement            partner's own statement (code + email)

Admin (X-Admin-Key, same gate as the revenue admin surface):
  GET  /api/admin/partners            list partners
  POST /api/admin/partners/checks     run verification checks
  POST /api/admin/partners/approve    approve (fresh checks must pass)
  POST /api/admin/partners/reject     reject with reason
  POST /api/admin/partners/tax-form   record a tax form (unblocks payouts)
  POST /api/admin/partners/profile    set payout email / wallet
  POST /api/admin/partners/statement  full statement incl. ledger detail
  POST /api/admin/partners/dispatch   (re)attempt one payout
  POST /api/admin/partners/run-monthly  dispatch monthly-cadence payouts
  POST /api/admin/partners/reverse    record a sale reversal (clawback)
  GET  /api/admin/partners/reconcile  ledger vs rail reconciliation
  POST /api/admin/partners/import-applications
                                      register existing Postgres
                                      applications into the program

Every admin action lands in the append-only partner ledger through
:mod:`sincor2.partner_program`; nothing here edits history.
"""
from __future__ import annotations

import logging

from flask import Blueprint, jsonify, render_template, request

from sincor2 import partner_program
from sincor2.admin_api_key import check_admin_header_key

log = logging.getLogger(__name__)

partner_program_bp = Blueprint("partner_program", __name__)


def _admin_denied():
    if not check_admin_header_key(request.headers.get("X-Admin-Key", "")):
        return jsonify({"error": "admin key required"}), 403
    return None


def _json_body() -> dict:
    return request.get_json(silent=True) or request.form.to_dict() or {}


# ---------------------------------------------------------------------------
# Public statement view
# ---------------------------------------------------------------------------

@partner_program_bp.route("/partners/statement", methods=["GET", "POST"])
def partner_statement_page():
    statement = None
    error = ""
    if request.method == "POST":
        try:
            from sincor2 import revenue_pipeline
            if not revenue_pipeline.rate_ok(
                    f"partner-statement:{request.remote_addr or 'unknown'}",
                    10, 3600):
                return (render_template("partner_statement.html",
                                        statement=None,
                                        error="Too many attempts. "
                                              "Try again in a little while."),
                        429)
        except Exception:
            pass
        code = (request.form.get("code") or "").strip()
        email = (request.form.get("email") or "").strip().lower()
        partner = partner_program.get_partner_by_code(code)
        if partner is None or partner["email"] != email:
            error = ("No partner matches that code and email pair. "
                     "Check both and try again.")
        else:
            statement = partner_program.partner_statement(
                partner["partner_id"])
            # The public statement never exposes rail references.
            for payout in statement["payouts"]:
                payout.pop("rail_ref", None)
    resp = render_template("partner_statement.html",
                           statement=statement, error=error)
    return resp


# ---------------------------------------------------------------------------
# Admin
# ---------------------------------------------------------------------------

@partner_program_bp.route("/api/admin/partners", methods=["GET"])
def admin_list_partners():
    denied = _admin_denied()
    if denied is not None:
        return denied
    return jsonify({"partners": partner_program.list_partners()})


@partner_program_bp.route("/api/admin/partners/checks", methods=["POST"])
def admin_run_checks():
    denied = _admin_denied()
    if denied is not None:
        return denied
    partner_id = _json_body().get("partner_id", "")
    outcome = partner_program.run_verification_checks(partner_id)
    status = 200 if outcome.get("ok") else 404
    return jsonify(outcome), status


@partner_program_bp.route("/api/admin/partners/approve", methods=["POST"])
def admin_approve():
    denied = _admin_denied()
    if denied is not None:
        return denied
    outcome = partner_program.approve_partner(
        _json_body().get("partner_id", ""), by="admin")
    return jsonify(outcome), 200 if outcome.get("ok") else 409


@partner_program_bp.route("/api/admin/partners/reject", methods=["POST"])
def admin_reject():
    denied = _admin_denied()
    if denied is not None:
        return denied
    body = _json_body()
    outcome = partner_program.reject_partner(
        body.get("partner_id", ""), by="admin",
        reason=body.get("reason", ""))
    return jsonify(outcome), 200 if outcome.get("ok") else 404


@partner_program_bp.route("/api/admin/partners/suspend", methods=["POST"])
def admin_suspend():
    denied = _admin_denied()
    if denied is not None:
        return denied
    body = _json_body()
    outcome = partner_program.suspend_partner(
        body.get("partner_id", ""), by="admin",
        reason=body.get("reason", ""))
    return jsonify(outcome), 200 if outcome.get("ok") else 404


@partner_program_bp.route("/api/admin/partners/reinstate", methods=["POST"])
def admin_reinstate():
    denied = _admin_denied()
    if denied is not None:
        return denied
    outcome = partner_program.approve_partner(
        _json_body().get("partner_id", ""), by="admin", reinstate=True)
    return jsonify(outcome), 200 if outcome.get("ok") else 409


@partner_program_bp.route("/api/admin/partners/tax-form", methods=["POST"])
def admin_tax_form():
    denied = _admin_denied()
    if denied is not None:
        return denied
    body = _json_body()
    partner = partner_program.record_tax_form(
        body.get("partner_id", ""), form=body.get("form", "W-9"))
    if partner is None:
        return jsonify({"ok": False, "error": "unknown partner"}), 404
    return jsonify({"ok": True, "partner": partner})


@partner_program_bp.route("/api/admin/partners/profile", methods=["POST"])
def admin_profile():
    denied = _admin_denied()
    if denied is not None:
        return denied
    body = _json_body()
    partner = partner_program.update_payout_profile(
        body.get("partner_id", ""),
        payout_email=body.get("payout_email"),
        wallet_address=body.get("wallet_address"))
    if partner is None:
        return jsonify({"ok": False, "error": "unknown partner"}), 404
    return jsonify({"ok": True, "partner": partner})


@partner_program_bp.route("/api/admin/partners/statement", methods=["POST"])
def admin_statement():
    denied = _admin_denied()
    if denied is not None:
        return denied
    statement = partner_program.partner_statement(
        _json_body().get("partner_id", ""))
    if statement is None:
        return jsonify({"ok": False, "error": "unknown partner"}), 404
    return jsonify({"ok": True, "statement": statement})


@partner_program_bp.route("/api/admin/partners/dispatch", methods=["POST"])
def admin_dispatch():
    denied = _admin_denied()
    if denied is not None:
        return denied
    outcome = partner_program.dispatch_payout(
        _json_body().get("payout_id", ""))
    return jsonify(outcome), 200 if outcome.get("ok") else 404


@partner_program_bp.route("/api/admin/partners/refresh-payout",
                          methods=["POST"])
def admin_refresh_payout():
    denied = _admin_denied()
    if denied is not None:
        return denied
    outcome = partner_program.refresh_payout(
        _json_body().get("payout_id", ""))
    return jsonify(outcome), 200 if outcome.get("ok") else 404


@partner_program_bp.route("/api/admin/partners/run-monthly", methods=["POST"])
def admin_run_monthly():
    denied = _admin_denied()
    if denied is not None:
        return denied
    return jsonify(partner_program.run_monthly_payouts())


@partner_program_bp.route("/api/admin/partners/reverse", methods=["POST"])
def admin_reverse():
    denied = _admin_denied()
    if denied is not None:
        return denied
    body = _json_body()
    outcome = partner_program.record_reversal(
        sale_ref=body.get("sale_ref", ""),
        reason=body.get("reason", "refund"))
    return jsonify(outcome), 200 if outcome.get("ok") else 404


@partner_program_bp.route("/api/admin/partners/reconcile", methods=["GET"])
def admin_reconcile():
    denied = _admin_denied()
    if denied is not None:
        return denied
    return jsonify(partner_program.reconcile())


@partner_program_bp.route("/api/admin/partners/import-applications",
                          methods=["POST"])
def admin_import_applications():
    """Register Postgres partner applications into the program registry.

    Applications recorded before this program existed carry no terms /
    opt-in attestations, so imported partners land in checks_pending
    until the missing attestations are on record — they cannot be
    approved (and cannot earn) until then.
    """
    denied = _admin_denied()
    if denied is not None:
        return denied
    from sincor2.partner_applications import get_partner_store
    store = get_partner_store()
    if store is None:
        return jsonify({"ok": False,
                        "error": "partner application store unavailable"}), 503
    imported, skipped = 0, 0
    for row in store.list_applications(limit=500):
        if partner_program.get_partner_by_email(row["email"]) is not None:
            skipped += 1
            continue
        partner_program.register_application(
            application_id=row["id"], email=row["email"],
            full_name=row["full_name"], company=row["company"])
        imported += 1
    return jsonify({"ok": True, "imported": imported, "skipped": skipped})

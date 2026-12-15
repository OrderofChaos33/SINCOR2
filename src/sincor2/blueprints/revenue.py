"""Revenue routes: referral links, the rewards program, scan lead capture.

  GET  /r/<code>              -> count click, set referral cookie, go home
  GET  /rewards               -> program page (policy, leaderboard, join)
  POST /rewards/join          -> create a referral code, email it, show it
  POST /scan/report           -> optional "email me my result" capture
  GET  /api/revenue/leads     -> admin view (X-Admin-Key) of leads+ledger

Posture
-------
* Fail-closed: with ``SINCOR_REVENUE_PIPELINE=0`` the capture routes
  answer a friendly notice and store nothing.
* Per-IP fixed-window limits (``revenue_pipeline.rate_ok``) stop form
  abuse; the honeypot field ``website`` must stay empty.
* Mail is sent by ``lead_notify``, which never raises. A lead is stored
  first and mailed second, so an outage never loses a lead.
* Nothing here accepts a price or a payment. Rewards are credited by
  ``revenue_pipeline.credit_engagement`` from a founder-approved payment
  record and approved by the founder before payout.
"""

from __future__ import annotations

import logging
import re
from urllib.parse import quote

from flask import (
    Blueprint,
    jsonify,
    make_response,
    redirect,
    render_template,
    request,
)

from sincor2 import lead_notify, revenue_pipeline
from sincor2.admin_api_key import (
    admin_key_rate_limit_response,
    check_admin_header_key,
    record_failed_admin_key_attempt,
)

logger = logging.getLogger("sincor2.revenue")

revenue_bp = Blueprint("revenue", __name__)

REF_COOKIE = "sincor_ref"
REF_COOKIE_DAYS = 90
MAX_CLICKS_PER_IP_PER_CODE = 30
MAX_REWARDS_JOIN_PER_IP_HOUR = 6
MAX_SCAN_REPORTS_PER_IP_HOUR = 12
MAX_FLAGSHIP_CLAIMS_PER_IP_HOUR = 6


def _client_ip() -> str:
    return request.remote_addr or "unknown"


def _disable_response(status: int = 503):
    return (
        render_template(
            "lead_notice.html",
            title="Not available right now",
            body="This form is temporarily closed. Please email us directly — we read every message.",
        ),
        status,
    )


@revenue_bp.get("/r/<code>")
def referral_redirect(code: str):
    code = (code or "").strip().upper()
    resp = redirect("/", code=302)
    if not revenue_pipeline.valid_code(code):
        return resp
    if not revenue_pipeline.rate_ok(f"click:{code}:{_client_ip()}", MAX_CLICKS_PER_IP_PER_CODE, 3600):
        return resp
    if revenue_pipeline.record_click(code):
        resp.set_cookie(
            REF_COOKIE, code, max_age=REF_COOKIE_DAYS * 86400, httponly=True, samesite="Lax",
            secure=request.is_secure,
        )
    resp.headers["Cache-Control"] = "no-store"
    return resp


def _current_ref() -> str:
    code = (request.args.get("ref") or request.cookies.get(REF_COOKIE) or "").strip().upper()
    if not revenue_pipeline.valid_code(code):
        return ""
    ref = revenue_pipeline.get_referral(code)
    return code if ref and ref.get("status") == "active" else ""


def _fmt_usd(cents: int) -> str:
    return f"${cents // 100:,}"


@revenue_bp.get("/rewards")
def rewards_page():
    policy = revenue_pipeline.reward_policy()
    board = revenue_pipeline.leaderboard(10)
    mine = None
    q = (request.args.get("code") or "").strip().upper()
    if revenue_pipeline.valid_code(q):
        ref = revenue_pipeline.get_referral(q)
        if ref:
            mine = {"code": ref["code"], "clicks": ref["clicks"], "signups": ref["signups"],
                    "paid_engagements": ref["paid_engagements"],
                    "credited_cents": ref["credited_cents"]}
    resp = make_response(
        render_template(
            "rewards.html",
            policy=policy,
            board=board,
            mine=mine,
            joined=request.args.get("joined") == "1",
            pipeline_on=revenue_pipeline.enabled(),
            direct_cap=_fmt_usd(policy["direct_cap_cents"]),
            second_cap=_fmt_usd(policy["second_cap_cents"]),
            floor=_fmt_usd(policy["min_engagement_cents"]),
            base_url=lead_notify._base_url(),
        )
    )
    resp.headers["Referrer-Policy"] = "no-referrer"
    resp.headers["X-Robots-Tag"] = "noindex"
    return resp


@revenue_bp.post("/rewards/join")
def rewards_join():
    if not revenue_pipeline.enabled():
        return _disable_response()
    if (request.form.get("website") or "").strip():  # honeypot
        return redirect("/rewards?joined=1", code=302)
    if not revenue_pipeline.rate_ok(f"join:{_client_ip()}", MAX_REWARDS_JOIN_PER_IP_HOUR, 3600):
        return render_template("lead_notice.html", title="Slow down",
                               body="Too many attempts from this connection. Try again in a little while."), 429
    email = (request.form.get("email") or "").strip()
    consent = (request.form.get("consent") or "").strip().lower() in ("on", "1", "yes", "true")
    # Consent and a valid address come first: never allocate a code for
    # someone who has not agreed to the program's email.
    if not consent or not revenue_pipeline.valid_email(email):
        err = "invalid_email"
        ref = None
    else:
        ref, err = revenue_pipeline.create_referral(email)
    if err or not consent or ref is None:
        return render_template(
            "rewards.html",
            policy=revenue_pipeline.reward_policy(),
            board=revenue_pipeline.leaderboard(10),
            mine=None, joined=False, pipeline_on=True, error=(
                "Enter a working email address and tick the consent box." if err == "invalid_email" or not consent
                else "That did not work. Please try again."),
            direct_cap=_fmt_usd(revenue_pipeline.reward_policy()["direct_cap_cents"]),
            second_cap=_fmt_usd(revenue_pipeline.reward_policy()["second_cap_cents"]),
            floor=_fmt_usd(revenue_pipeline.reward_policy()["min_engagement_cents"]),
            base_url=lead_notify._base_url(),
        ), 400
    lead_id, _ = revenue_pipeline.record_lead(
        "referral_join", email, source="rewards", ref_code="", meta={"code": ref["code"]}
    )
    sent = lead_notify.send_referral_welcome(ref)
    if lead_id:
        revenue_pipeline.mark_lead(lead_id, ack_sent=(sent.get("status") == "sent"))
    return redirect(f"/rewards?code={ref['code']}&joined=1", code=303)



PILOT_REF_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9 _.#/:\-]{2,60}$")


def _flagship_context(**extra):
    from sincor2 import revenue_pipeline as rp

    ctx = {
        "pilot_credit": _fmt_usd(rp.pilot_credit_cents()),
        "flagship_price": _fmt_usd(rp.FLAGSHIP_CENTS),
        "balance_after": _fmt_usd(rp.credit_balance_cents()),
        "credit_days": rp.PILOT_CREDIT_DAYS,
        "prefill_email": "",
        "prefill_ref": "",
        "sent": False,
        "pipeline_on": rp.enabled(),
    }
    ctx.update(extra)
    return ctx


@revenue_bp.get("/venom/flagship")
def flagship_upgrade():
    """Pilot -> Flagship upgrade page: claim the $3,500 Pilot credit."""
    e = (request.args.get("e") or "").strip()
    ref = (request.args.get("ref") or "").strip()[:60]
    resp = make_response(
        render_template(
            "flagship_upgrade.html",
            **_flagship_context(
                prefill_email=e if revenue_pipeline.valid_email(e) else "",
                prefill_ref=ref if PILOT_REF_RE.match(ref) else "",
                sent=request.args.get("sent") == "1",
            ),
        )
    )
    resp.headers["Referrer-Policy"] = "no-referrer"
    return resp


@revenue_bp.post("/venom/flagship/claim")
def flagship_claim():
    """Store a Flagship credit claim; owner alerted; customer acknowledged."""
    if not revenue_pipeline.enabled():
        return _disable_response()
    if (request.form.get("website") or "").strip():  # honeypot
        return redirect("/venom/flagship?sent=1", code=302)
    if not revenue_pipeline.rate_ok(
        f"flagship:{_client_ip()}", MAX_FLAGSHIP_CLAIMS_PER_IP_HOUR, 3600
    ):
        return render_template(
            "lead_notice.html", title="Slow down",
            body="Too many attempts from this connection. Try again in a little while."), 429
    email = (request.form.get("email") or "").strip()
    ref = (request.form.get("pilot_ref") or "").strip()[:60]
    notes = (request.form.get("notes") or "").strip()[:2000]
    consent = (request.form.get("consent") or "").strip().lower() in ("on", "1", "yes", "true")
    if not consent or not revenue_pipeline.valid_email(email) or not PILOT_REF_RE.match(ref):
        return render_template(
            "lead_notice.html", title="Check your details",
            body="Enter the email you used for the Pilot, your invoice or payment reference, and tick the consent box."), 400
    ref_code = ""
    try:
        cookie = request.cookies.get(REF_COOKIE, "")
        ref_code = cookie if revenue_pipeline.valid_code(cookie) else ""
    except Exception:
        ref_code = ""
    detail = f"[Flagship credit claim — pilot ref: {ref}]\n{notes}"[:4000]
    lead_id, err = revenue_pipeline.record_lead(
        "sales_inquiry", email, source="flagship_credit_claim", detail=detail, ref_code=ref_code,
    )
    if err or not lead_id:
        return render_template(
            "lead_notice.html", title="That did not work",
            body="We could not save that. Please email court@getsincor.com instead."), 400
    lead_notify.process_lead(lead_id)
    return redirect(f"/venom/flagship?sent=1&ref={quote(ref)}", code=303)


@revenue_bp.post("/scan/report")
def scan_report():
    """Optional capture after a free scan. Stores rating/counts only."""
    if not revenue_pipeline.enabled():
        return _disable_response()
    if (request.form.get("website") or "").strip():
        return redirect("/scan", code=302)
    if not revenue_pipeline.rate_ok(f"report:{_client_ip()}", MAX_SCAN_REPORTS_PER_IP_HOUR, 3600):
        return render_template("lead_notice.html", title="Slow down",
                               body="Too many attempts from this connection. Try again in a little while."), 429
    email = (request.form.get("email") or "").strip()
    consent = (request.form.get("consent") or "").strip().lower() in ("on", "1", "yes", "true")
    rating = (request.form.get("rating") or "").strip().upper()[:1]
    counts = {}
    for k in ("CRITICAL", "HIGH", "MEDIUM", "LOW"):
        try:
            counts[k] = max(0, min(1_000_000, int(request.form.get(k.lower(), "0") or 0)))
        except ValueError:
            counts[k] = 0
    if not consent or not revenue_pipeline.valid_email(email):
        return render_template(
            "lead_notice.html",
            title="Check your details",
            body="Enter a working email address and tick the consent box so we can send your result. "
                 "The scan result above stays available to you either way."), 400
    lead_id, err = revenue_pipeline.record_lead(
        "scan_result", email, source="scan", rating=rating if rating in "ABCDF" else "",
        ref_code=_current_ref(), meta={"counts": counts},
    )
    if err:
        return render_template("lead_notice.html", title="That did not work",
                               body="We could not save that. Please email us instead."), 400
    lead_notify.process_lead(lead_id)
    return redirect("/store/venom-security-review?from=scan", code=303)


@revenue_bp.get("/api/revenue/leads")
def revenue_leads():
    key = request.headers.get("X-Admin-Key", "")
    if not check_admin_header_key(key):
        if record_failed_admin_key_attempt(request.remote_addr or ""):
            return admin_key_rate_limit_response()
        return jsonify({"error": "admin key required"}), 403
    try:
        limit = max(1, min(int(request.args.get("limit", "100")), 500))
    except ValueError:
        limit = 100
    leads = revenue_pipeline.list_leads(limit)
    for lead in leads:
        lead["email"] = revenue_pipeline.mask_email(lead["email"])
    return jsonify(
        {
            "stats": revenue_pipeline.stats(),
            "chain_intact": revenue_pipeline.verify_chain(),
            "policy": revenue_pipeline.reward_policy(),
            "leads": leads,
            "leaderboard": revenue_pipeline.leaderboard(50),
        }
    )


@revenue_bp.get("/api/revenue/referral/<code>")
def revenue_referral(code: str):
    """Admin: one referral's counters (no lead PII beyond the masked owner)."""
    if not check_admin_header_key(request.headers.get("X-Admin-Key", "")):
        return jsonify({"error": "admin key required"}), 403
    ref = revenue_pipeline.get_referral(code)
    if not ref:
        return jsonify({"error": "unknown referral"}), 404
    ref["owner_email"] = revenue_pipeline.mask_email(ref["owner_email"])
    return jsonify(ref)

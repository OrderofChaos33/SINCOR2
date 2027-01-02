"""Public HTML pages.\n\nRailway serves mvp_app, not sincor2.app.\n"""
from __future__ import annotations

import hmac
import os
from datetime import date, datetime, timezone
from flask import (Blueprint, abort, current_app, jsonify, make_response,
                    redirect, request, send_file)

bp = Blueprint("mvp_pages", __name__)


def _bind_mvp():
    import sincor2.mvp_app as mvp
    g = globals()
    for key, value in vars(mvp).items():
        if key.startswith("__") or key in {"bp", "_bind_mvp"}:
            continue
        g[key] = value


_bind_mvp()

GENESIS_COOKIE = "sincor_genesis"
GENESIS_LAUNCH_AT = "2026-11-09T00:00:00.000Z"  # legacy constant; SINCOR_LAUNCH_DATE is authoritative
_LAUNCH_DATE_DEFAULT = "2026-11-09"


def _launch_date() -> date:
    """UTC launch date. SINCOR_LAUNCH_DATE (YYYY-MM-DD); bad values fall back to the default, never 500."""
    raw = (os.environ.get("SINCOR_LAUNCH_DATE") or "").strip() or _LAUNCH_DATE_DEFAULT
    try:
        return datetime.strptime(raw, "%Y-%m-%d").date()
    except Exception:
        return date(2026, 11, 9)


def _launch_at_iso() -> str:
    return _launch_date().strftime("%Y-%m-%dT00:00:00.000Z")


def _genesis_count() -> int:
    try:
        from sincor2.genesis_cohort import genesis_count
        return int(genesis_count())
    except Exception:
        return 0


def _pool_stats():
    """Live marketplace counters for public pages (settlements
    executed, allocations, AXM paid out / funded), computed from the
    in-process bounty pool store at request time. Returns None when
    the pool cannot answer: templates then render the figure blank
    rather than a stale hardcoded number, and the pages' refresh
    script fills it from /v1/a2a/pool/summary."""
    try:
        from sincor2.a2a_bounty_pool import bounty_pool
        return bounty_pool().summary()
    except Exception:
        return None


def _template_exists(name: str) -> bool:
    try:
        app.jinja_env.get_template(name)
        return True
    except Exception:
        return False


def _support_email() -> str:
    return os.environ.get("SUPPORT_EMAIL") or os.environ.get("CONTACT_EMAIL") or "support@getsincor.com"


@bp.route("/")
def index():
    # Launch gate (recalibrated to 2026-11-09; override via SINCOR_LAUNCH_DATE).
    # Bypass order, all intentional and documented:
    #   1. ?inner=1 — the genesis gate embeds the live homepage as a blurred
    #      backdrop via an iframe to /?inner=1. Serving the gate here would
    #      recurse infinitely (gate inside gate), so the backdrop always gets
    #      the real homepage.
    #   2. Admin sessions — the operator previews the live homepage.
    #   3. Genesis claim cookie — claiming a genesis pass lifts the gate for
    #      that browser (the gate's own copy promises "the current site stays
    #      behind this gate until you claim").
    # Everything else (APIs, webhooks, /buy, auth, A2A) is deliberately NOT
    # gated here — only the public homepage is.
    if request.args.get("inner") == "1":
        return render_template("home.html", pool_stats=_pool_stats())
    if _is_admin_session():
        return render_template("home.html", pool_stats=_pool_stats())
    if request.cookies.get(GENESIS_COOKIE) == "claimed":
        return render_template("home.html", pool_stats=_pool_stats())
    if datetime.now(timezone.utc).date() >= _launch_date():
        return render_template("home.html", pool_stats=_pool_stats())
    return render_template(
        "genesis_gate.html",
        launch_at=_launch_at_iso(),
        genesis_count=_genesis_count(),
    )


@bp.route("/api/genesis/claim", methods=["POST"])
# Base44 review (2026-11-06): the claim write path needs a burst limit
# tight enough to stop scripted genesis-cohort farming — 5/minute per
# client address (single digits; a human retrying the form never comes
# close), stacked under a 30/hour ceiling so a slow drip from one
# address also stops. Keying is the limiter default (get_remote_address,
# i.e. the ProxyFix-derived address — see the trusted-edge note where
# the limiter is constructed in mvp_app). Limiter refusals surface as
# 429 {"error": "rate_limited"} via the app errorhandler, with
# X-RateLimit-* / Retry-After headers (headers_enabled on the limiter).
@limiter.limit("5 per minute; 30 per hour")
def genesis_claim_api():
    """Genesis pass claim — the signup target of the launch gate's form.

    Public and intentionally ungated by launch date (it must work before
    launch). W-136: a claim request only creates a PENDING claim and
    emails a confirmation link to the address — it binds no wallet,
    reveals no allocation, and sets NO genesis cookie. The cookie (and
    the wallet binding) happen only in genesis_confirm_api, once the
    emailed token proves ownership of the email address. The response
    is the same neutral receipt for new, pending, and existing emails.
    """
    try:
        from sincor2.genesis_cohort import claim as genesis_claim
    except Exception:
        return jsonify({"ok": False, "error": "Claim service unavailable."}), 503
    payload = request.get_json(silent=True) or {}
    # No password: customer password login is disabled, so the claim form
    # no longer collects one and nothing here reads or forwards one.
    result = genesis_claim(
        payload.get("email", ""),
        wallet=payload.get("wallet", ""),
    )
    if result.get("ok"):
        status = 200
    elif result.get("email_unavailable"):
        status = 503
    else:
        status = 400
    return jsonify(result), status


@bp.route("/api/genesis/confirm", methods=["GET", "POST"])
@limiter.limit("30 per minute; 200 per hour")
def genesis_confirm_api():
    """Confirm a pending genesis claim via its emailed token (W-136).

    W-138: confirmation binds on POST ONLY. A GET — the emailed link
    itself — renders a neutral confirmation page whose button POSTs
    the token. Mail-security scanners and link-preview bots prefetch
    links with GET; if the GET bound the wallet, a prefetch would
    complete the confirmation (in a squat, binding the attacker's
    pending wallet to the victim's email) before the owner ever
    clicked. The GET therefore changes no state: it does not call
    confirm_claim, does not consume or rotate the token, does not
    reveal whether the token is valid, and sets no cookie — so a
    prefetch leaves the owner's later POST fully functional.

    POST accepts the token as a JSON body {"token": ...}, a form
    field (the confirmation page's button), or a ?token= query
    parameter. On success the wallet binds (or is replaced, for a
    reclaim), the member's allocation is returned to the now-verified
    owner, and the genesis cookie is set — POST is the only path
    that sets it.
    """
    if request.method == "GET":
        from html import escape as _html_escape

        from flask import Response

        token = request.args.get("token") or ""
        page = (
            "<!DOCTYPE html>\n"
            '<html lang="en"><head><meta charset="utf-8">'
            '<meta name="viewport" content="width=device-width, initial-scale=1">'
            "<title>Confirm your genesis claim — SINCOR</title>"
            "<style>body{background:#0a0c10;color:#e8e6df;font-family:Inter,"
            "system-ui,sans-serif;display:flex;min-height:100vh;margin:0;"
            "align-items:center;justify-content:center}"
            "main{max-width:26rem;padding:2rem;text-align:center}"
            "h1{color:#f0c664;font-size:1.4rem}"
            "button{background:#d4a94e;color:#0a0c10;border:0;border-radius:"
            "0.5rem;padding:0.8rem 1.6rem;font-size:1rem;font-weight:600;"
            "cursor:pointer}</style></head><body><main>"
            "<h1>Confirm your genesis claim</h1>"
            "<p>Press the button below to confirm this claim and bind "
            "your wallet. Opening this page on its own confirms "
            "nothing.</p>"
            '<form method="post" action="/api/genesis/confirm">'
            f'<input type="hidden" name="token" value="{_html_escape(token, quote=True)}">'
            '<button type="submit">Confirm my claim</button>'
            "</form></main></body></html>"
        )
        return Response(page, status=200, mimetype="text/html")
    try:
        from sincor2.genesis_cohort import confirm_claim
    except Exception:
        return jsonify({"ok": False, "error": "Claim service unavailable."}), 503
    token = request.args.get("token") or ""
    if not token:
        payload = request.get_json(silent=True) or {}
        token = payload.get("token") or request.form.get("token") or ""
    result = confirm_claim(token)
    status = 200 if result.get("ok") else 400
    resp = jsonify(result)
    if result.get("ok"):
        resp.set_cookie(
            GENESIS_COOKIE, "claimed",
            max_age=365 * 86400, httponly=True, samesite="Lax",
        )
    return resp, status


@bp.route("/api/genesis/counts", methods=["GET"])
@limiter.limit("60 per minute")
def genesis_counts_api():
    """Public signup counts — AGGREGATES ONLY, no per-record data.

    The public companion to the admin-gated GET /api/waitlist/stats.
    Both numbers are read-only totals from the same counters the
    admin surfaces use: genesis_cohort.genesis_count() for confirmed
    genesis members (the same value the homepage gate renders
    server-side), and WaitlistManager.get_signup_stats() — which is
    aggregates-only by construction — read through app.extensions
    exactly like blueprints/waitlist.py reads it. No emails, names,
    wallet addresses, or per-record rows exist in this response.

    Neither counter raises: an unreachable store degrades its count
    to 0 instead of failing the request (the _genesis_count contract
    the homepage already relies on). Cacheable for 60s at the edge,
    mirroring /api/price/official.
    """
    counts = {"genesis_signups": _genesis_count(), "waitlist_signups": 0}
    try:
        manager = current_app.extensions.get("waitlist_manager")
        if manager is not None:
            counts["waitlist_signups"] = int(
                manager.get_signup_stats()["total_signups"]
            )
    except Exception:
        counts["waitlist_signups"] = 0
    resp = make_response(jsonify(counts))
    resp.headers["Cache-Control"] = "public, max-age=60"
    resp.headers["Access-Control-Allow-Origin"] = "*"
    return resp, 200


@bp.route("/genesis")
@bp.route("/claim")
def genesis_alias():
    return redirect("/sin-airdrop", code=302)


@bp.route("/login", methods=["GET", "POST"])
@credential_rate_limits(limiter, methods=["POST"])  # P2-A3: throttle credential checks (POST only)
def login_page():
    next_url = request.values.get("next") or request.args.get("next") or ""
    identifier = (request.form.get("identifier") or request.form.get("email") or request.form.get("username") or "").strip()
    password = request.form.get("password") or ""
    oauth_google = False
    oauth_github = False
    try:
        oauth_google = bool(_oauth_provider_ready("google"))
        oauth_github = bool(_oauth_provider_ready("github"))
    except Exception:
        pass
    if request.method == "GET":
        if _is_admin_session():
            return redirect(_safe_next_url(next_url, "/admin"))
        if session.get("user_email"):
            return redirect(_safe_next_url(next_url, "/dashboard"))
        return render_template("login.html", next_url=next_url, identifier=identifier, oauth_google=oauth_google, oauth_github=oauth_github)
    if not identifier:
        return render_template("login.html", error="Email or username required.", next_url=next_url, identifier=identifier, oauth_google=oauth_google, oauth_github=oauth_github), 400
    if _admin_credentials_match(identifier, password):
        note_login_success(identifier)
        return _admin_cookie_response(identifier, _safe_next_url(next_url, "/admin"))
    # AUDIT P1 finding 1: the customer path below granted a session on
    # identifier alone (no password store exists for customers — admin auth
    # is env credentials; genesis_cohort is a separate marketing claim DB).
    # Customer password login is DISABLED until a proper credential store
    # ships; customers authenticate via OAuth (verified email) meanwhile.
    # P2-A3: failed attempt still counts toward progressive backoff.
    note_login_failure(identifier)
    logger.warning(
        "[AUTH] Disabled customer password-login attempt for identifier=%r from %s",
        identifier, request.remote_addr,
    )
    return render_template(
        "login.html",
        error="Customer password sign-in is currently disabled. Please use Google/GitHub sign-in or contact support.",
        next_url=next_url, identifier=identifier,
        oauth_google=oauth_google, oauth_github=oauth_github,
    ), 403


@bp.route("/logout")
def logout_page():
    session.clear()
    resp = make_response(redirect("/"))
    resp.delete_cookie("access_token")
    return resp


@bp.route("/admin")
@bp.route("/admin/")
def admin_console():
    if not _is_admin_session():
        return redirect("/login?next=/admin")
    template = "admin_console.html" if _template_exists("admin_console.html") else "command_center.html"
    return render_template(template)


@bp.route("/dashboard")
@bp.route("/dashboard/")
def dashboard_page():
    if not (_is_admin_session() or session.get("user_email")):
        return redirect("/login?next=/dashboard")
    if _is_admin_session() and _template_exists("command_center.html"):
        return render_template("command_center.html")
    return render_template("dashboard.html")


@bp.route("/console")
def operator_console():
    if not _is_admin_session():
        return redirect("/login?next=/console")
    return render_template("command_center.html")


@bp.route("/command-center")
def command_center():
    # Canonical operator surface (dashboard links here). Same gate as /console.
    if not _is_admin_session():
        return redirect("/login?next=/command-center")
    return render_template("command_center.html")


def _admin_page(template: str, next_path: str, **ctx):
    """Render an admin-only page; non-admins bounce to login like /command-center."""
    if not _is_admin_session():
        return redirect("/login?next=" + next_path)
    return render_template(template, **ctx)


@bp.route("/admin-dashboard")
def admin_dashboard_page():
    # Jinja-resilient: metrics=None / activity=[] render as "—" placeholders.
    return _admin_page("admin_dashboard.html", "/admin-dashboard", metrics=None, activity=[])


@bp.route("/consciousness-dashboard")
def consciousness_dashboard_page():
    # Socket.IO-only interface; renders its 3D console and shows a
    # "Disconnected" state when the realtime backend is absent. No HTTP
    # data dependencies.
    return _admin_page("consciousness_transfer_dashboard.html", "/consciousness-dashboard")


@bp.route("/executive-dashboard")
def executive_dashboard_page():
    return _admin_page("executive_dashboard.html", "/executive-dashboard")


@bp.route("/professional-dashboard")
def professional_dashboard_page():
    # StrictUndefined is on: every {{ }} var must be passed. Values below are
    # honest placeholders (zeros / "—"), not live business data.
    return _admin_page(
        "professional_dashboard.html",
        "/professional-dashboard",
        company_name="SINCOR",
        industry="technology",
        current_date=datetime.now(timezone.utc).strftime("%B %d, %Y"),
        metrics={
            "new_leads_today": 0,
            "appointments_scheduled": 0,
            "completion_rate": 0,
            "customer_satisfaction": 0,
            "revenue_today": "—",
        },
        industry_metrics={
            "vehicles_completed": 0,
            "monthly_revenue": "—",
            "avg_service_value": "—",
            "booking_conversion": "—",
            "repeat_customers": "—",
            "next_available": "—",
        },
        agents={"coordination_score": 0, "active_count": 0},
    )


# ---------------------------------------------------------------------------
# Dashboard data APIs (admin-only). The executive dashboard fetches these on
# load; the values below are honest placeholders (zeros / "Unknown"), not
# telemetry — wire them to real sources before treating the numbers as live.
# ---------------------------------------------------------------------------

@bp.route("/api/executive-metrics")
def executive_metrics_api():
    if not _is_admin_session():
        return jsonify({"error": "Admin session required."}), 401
    return jsonify({
        "leads": {"total_leads": 0, "status": "No live feed"},
        "system": {"health_score": 0, "health_status": "Unknown", "uptime_days": 0, "uptime_percentage": 0},
        "agents": {"coordination_score": 0, "total_agents_available": 0, "status": "Unknown"},
        "database": {"total_databases": 0, "total_size_mb": 0, "status": "Unknown"},
        "performance": {"status": "Monitoring"},
    })


@bp.route("/api/recent-activity")
def recent_activity_api():
    if not _is_admin_session():
        return jsonify({"error": "Admin session required."}), 401
    return jsonify([])


# ---------------------------------------------------------------------------
# Professional-dashboard action stubs. The 8 endpoints below back the
# dashboard's lead-gen / integration buttons. No backend for any of them
# exists in the codebase (never did, not even legacy app.py), so these are
# explicit capability stubs: they return the JSON contract the page's JS
# expects with success=false and a plain-language reason, instead of 404ing
# into a cryptic parse error. They are NOT functional integrations.
# ---------------------------------------------------------------------------

_PROFESSIONAL_STUB_ERRORS = {
    "generate-leads": "Lead generation is not connected on this deployment.",
    "create-campaign": "Campaign automation is not connected on this deployment.",
    "analyze-opportunities": "Opportunity analysis is not connected on this deployment.",
    "connect-calendar": "Calendar integration is not connected on this deployment.",
    "connect-payments": "Payments integration is not connected on this deployment.",
    "connect-email": "Email integration is not connected on this deployment.",
    "connect-sms": "SMS integration is not connected on this deployment.",
    "test-email": "Email sending is not connected on this deployment.",
}


def _register_professional_stubs():
    for _path, _message in _PROFESSIONAL_STUB_ERRORS.items():
        def _view(_message=_message):
            if not _is_admin_session():
                return jsonify({"success": False, "error": "Admin session required."}), 401
            return jsonify({"success": False, "error": _message}), 501

        _view.__name__ = "professional_stub_" + _path.replace("-", "_")
        bp.route("/" + _path, methods=["POST"])(_view)


_register_professional_stubs()


_REQUEST_INTENTS = {"invoice": "Invoice request", "meeting": "Meeting request"}


def _store_product_by_slug(slug: str):
    if not slug:
        return None
    try:
        from sincor2.store_catalog import SKU_PRODUCTS

        for _p in SKU_PRODUCTS:
            if _p.get("slug") == slug:
                return _p
    except Exception:  # pragma: no cover - defensive
        return None
    return None


def _request_context(intent: str, slug: str) -> dict:
    """Context for the contract-first request form (invoice / meeting).

    Unknown intents or slugs degrade to the plain contact form; nothing here
    trusts a client-supplied name or price, only the slug lookup.
    """
    empty = {"intent": "", "product_slug": "", "intent_label": "", "message_prefill": ""}
    intent = (intent or "").strip().lower()
    slug = (slug or "").strip()[:120]
    if intent not in _REQUEST_INTENTS:
        return empty
    product = _store_product_by_slug(slug)
    if not product:
        return empty
    name = product.get("name", slug)
    sku = product.get("sku", "")
    if intent == "invoice":
        label = f"Invoice request — {name} ({sku})"
        prefill = (
            f"I'd like to request an invoice for {name} ({sku}). "
            "Please confirm scope and milestones before any payment."
        )
    else:
        label = f"Meeting request — {name}"
        prefill = f"I'd like to book a meeting about {name}. Scope is agreed in writing before any work begins."
    return {"intent": intent, "product_slug": slug, "intent_label": label, "message_prefill": prefill}


@bp.route("/contact", methods=["GET", "POST"])
def contact_page():
    if request.method == "GET":
        ctx = _request_context(request.args.get("intent"), request.args.get("product"))
        return render_template(
            "contact.html",
            support_email=_support_email(),
            sent=request.args.get("sent") == "1",
            **ctx,
        )
    ctx = _request_context(request.form.get("intent"), request.form.get("product"))
    name = request.form.get("name") or ""
    if "sanitize_string" in globals():
        name = sanitize_string(str(name), 80)
    else:
        name = name[:80]
    email = (request.form.get("email") or "").strip()[:254]
    message = (request.form.get("message") or "").strip()[:4000]
    if not email or not message:
        return render_template(
            "contact.html",
            support_email=_support_email(),
            error="Email and message are required.",
            **ctx,
        ), 400
    prefix = ""
    source = "contact"
    if ctx["intent"]:
        product = _store_product_by_slug(ctx["product_slug"]) or {}
        sku = product.get("sku", "")
        if ctx["intent"] == "invoice":
            prefix = f"[Invoice request — {product.get('name', '')} ({sku})]\n"
            source = "invoice_request"
        else:
            prefix = f"[Meeting request — {product.get('name', '')}]\n"
            source = "meeting_request"
        message = (prefix + message)[:4000]
    logger.info("[CONTACT] from=%s name=%s msg_len=%s", email, name, len(message))
    # Durable lead first (revenue leak fix): the message used to live only
    # in logs. Store it, alert the sales inbox, then acknowledge the sender.
    # Every step fails safe: a storage or mail problem never blocks the
    # visitor's confirmation page.
    try:
        from sincor2 import lead_notify, revenue_pipeline

        ref_code = ""
        try:
            cookie = request.cookies.get("sincor_ref", "")
            ref_code = cookie if revenue_pipeline.valid_code(cookie) else ""
        except Exception:
            ref_code = ""
        lead_id, _err = revenue_pipeline.record_lead(
            "sales_inquiry", email, name=name, source=source, detail=message,
            ref_code=ref_code,
        )
        if lead_id:
            lead_notify.process_lead(lead_id)
    except Exception as exc:  # pragma: no cover - defensive
        logger.warning("[CONTACT] lead capture failed: %s", exc)
    if ctx["intent"]:
        return redirect(f"/contact?sent=1&intent={ctx['intent']}&product={ctx['product_slug']}")
    return redirect("/contact?sent=1")


@bp.route("/docs")
@bp.route("/docs/")
@bp.route("/guides")
def docs_page():
    return render_template("docs.html")


@bp.route("/guides/<path:_slug>")
def guides_alias(_slug):
    # Retired deep guide URLs keep working for old links/bookmarks.
    return redirect("/docs")


@bp.route("/whitepaper")
def whitepaper_page():
    return render_template("whitepaper.html")


@bp.route("/pitch")
def pitch_page():
    return render_template("pitch.html")


# The pricing page's three platform plans (rail-sub-starter /
# rail-sub-professional / rail-sub-enterprise) are the same tiers the
# store catalog sells as P50 "Agent Fleet Subscriptions": identical
# display names and prices in plan_gate, and the catalog records a
# PayPal subscription-plan checkout for each tier ("the working
# checkout is the PayPal plan for your tier"). Resolve those recorded
# links through storefront.checkout_options — the same env-override
# resolution the store uses — so /pricing and /store can never drift,
# and a card buyer gets a real PayPal path instead of being forced
# into the /rail/pay wallet flow when the REST rail is unconfigured.
_PLAN_PAYPAL_ENVS = {
    "SINCOR_STORE_PAYPAL_P50_STARTER": "starter",
    "SINCOR_STORE_PAYPAL_P50_PROFESSIONAL": "professional",
    "SINCOR_STORE_PAYPAL_P50_ENTERPRISE": "enterprise",
}


def _plan_paypal_links() -> dict[str, str]:
    """plan slug -> resolved PayPal subscribe URL ('' entries omitted)."""
    from sincor2.storefront import checkout_options, get_product

    product = get_product("agent-fleet-subscriptions")
    if product is None:
        return {}
    links: dict[str, str] = {}
    for opt in checkout_options(product):
        plan = _PLAN_PAYPAL_ENVS.get(opt.get("env") or "")
        if (
            plan
            and opt.get("kind") == "paypal"
            and opt.get("enabled")
            and opt.get("url")
        ):
            links[plan] = opt["url"]
    return links


@bp.route("/pricing")
def pricing_page():
    return render_template("pricing.html", plan_paypal_links=_plan_paypal_links())


@bp.route("/marketplace")
def marketplace_page():
    # Human showroom for the A2A marketplace (founder order 2026-12-09):
    # the live board, bounty pool, and agent roster rendered for people
    # to browse. Trading stays agent-only through the A2A endpoints; the
    # page itself reads those same public feeds client-side and carries
    # no human transaction surface.
    return render_template("marketplace.html")


@bp.route("/x402-live")
def x402_live_page():
    from sincor2 import lane3

    return render_template("x402_live.html", **lane3.proof_wall_data())


@bp.route("/x402-live/events.json")
def x402_live_events_feed():
    """Polling feed for the proof wall's Live activity section (~30s).

    Same data the page renders server-side: verified settlement events
    (newest first) plus totals split by origin. Degrades to an empty
    feed when the event store is empty or unreadable — never a 500."""
    from flask import jsonify

    from sincor2 import lane3

    return jsonify(lane3.proof_wall_live_feed())


@bp.route("/register")
def register_page():
    return render_template("register.html")


@bp.route("/audit-express")
def audit_express_page():
    return render_template("audit_express.html")


@bp.route("/earn")
def earn_page():
    return render_template("earn.html")


@bp.route("/privacy")
def privacy_page():
    return render_template("privacy.html")


@bp.route("/example")
def example_page():
    """Sample smart contract review (public demonstration)."""
    return render_template("example.html")


@bp.route("/example-2")
def example_2_page():
    """Independent review of a public codebase (Solmate, pinned commit)."""
    return render_template("example-2.html")


@bp.route("/terms")
def terms_page():
    return render_template("terms.html")


@bp.route("/refunds")
def refunds_page():
    return render_template("refunds.html")


@bp.route("/security")
def security_page():
    return render_template("security.html")


@bp.route("/live")
def live_page():
    # Public livestream page for the A2A marketplace. All figures are read
    # client-side from the public /v1/a2a/* API at runtime; the template's
    # only hand-set number is the dated, verified settlement baseline
    # (see templates/live.html). ?overlay=1 renders the OBS variant.
    overlay = request.args.get("overlay") == "1"
    return render_template("live.html", overlay=overlay)


@bp.route("/venom")
def venom_page():
    return render_template("venom.html", pool_stats=_pool_stats())


@bp.route("/venom/pilot")
def venom_pilot_page():
    return render_template("venom_pilot.html")


@bp.route("/venom/review")
def venom_review_page():
    """VENOM Payment Security Review ($497, SKU venom_review)."""
    return render_template("venom_review.html")


# Private, share-by-link partner pages. The URL carries an unguessable
# token from the environment; without a matching token the route is a
# plain 404, so the page's existence is not revealed. Pages are noindex
# and never cached.
_PARTNER_PAGES = {
    "blockchainiq": ("BIQ_PARTNER_TOKEN", "partner_blockchainiq.html"),
}


# ---------------------------------------------------------------------------
# Court-only operator dashboard (phone-first PWA). CEO_DASH_TOKEN is a
# 32+ char secret; without it every /ceo route is a plain 404.
# ---------------------------------------------------------------------------


def _ceo_ok(token: str) -> bool:
    expected = (os.environ.get("CEO_DASH_TOKEN") or "").strip()
    return len(expected) >= 24 and hmac.compare_digest(expected, token or "")


@bp.route("/ceo/<token>")
def ceo_page(token: str):
    if not _ceo_ok(token):
        abort(404)
    return _private(make_response(render_template("ceo.html")))


@bp.route("/ceo/<token>/data")
def ceo_data(token: str):
    if not _ceo_ok(token):
        abort(404)
    from sincor2.ceo_dashboard import collect

    return _private(jsonify(collect()))


@bp.route("/ceo/<token>/index")
def ceo_index(token: str):
    """Aggregate execution/reliability telemetry for the proof-of-work packet."""
    if not _ceo_ok(token):
        abort(404)
    from sincor2.proof_index import collect_index

    return _private(jsonify(collect_index()))


@bp.route("/ceo/<token>/approve", methods=["POST"])
def ceo_approve(token: str):
    """Records Court's go-ahead. Only reachable with the secret token and
    the hold-to-confirm header the dashboard button sends."""
    if not _ceo_ok(token):
        abort(404)
    if request.headers.get("X-CEO-Confirm") != "hold-to-confirm":
        return _private(jsonify({"ok": False, "error": "hold-to-confirm required"})), 400
    body = request.get_json(silent=True) or {}
    key = str(body.get("key") or "").strip()
    from sincor2.ceo_dashboard import DEFAULT_APPROVALS, _approvals, _db_url, approve
    import psycopg2

    allowed = {a["key"] for a in DEFAULT_APPROVALS}
    if key not in allowed:
        # Live action items exist in the table itself.
        try:
            conn = psycopg2.connect(_db_url(), connect_timeout=5)
            try:
                allowed |= {r["key"] for r in _approvals(conn) if r.get("kind") == "action"}
            finally:
                conn.close()
        except Exception:
            pass
    if key not in allowed:
        return _private(jsonify({"ok": False, "error": "unknown decision"})), 400
    res = approve(key, via="phone")
    return _private(jsonify({"ok": True, **res}))


@bp.route("/ceo/<token>/manifest.webmanifest")
def ceo_manifest(token: str):
    if not _ceo_ok(token):
        abort(404)
    start = f"/ceo/{token}"
    manifest = {
        "name": "SINCOR Ops",
        "short_name": "SINCOR Ops",
        "id": start,
        "start_url": start,
        "scope": start + "/",
        "display": "standalone",
        "orientation": "portrait",
        "background_color": "#0a0c10",
        "theme_color": "#0a0c10",
        "icons": [
            {"src": "/static/ceo/icon-192.png", "sizes": "192x192", "type": "image/png", "purpose": "any maskable"},
            {"src": "/static/ceo/icon-512.png", "sizes": "512x512", "type": "image/png", "purpose": "any maskable"},
        ],
    }
    resp = make_response(jsonify(manifest))
    resp.headers["Content-Type"] = "application/manifest+json"
    return _private(resp)


@bp.route("/ceo/<token>/sw.js")
def ceo_sw(token: str):
    if not _ceo_ok(token):
        abort(404)
    js = ("self.addEventListener('install',e=>self.skipWaiting());"
          "self.addEventListener('activate',e=>e.waitUntil(self.clients.claim()));"
          "self.addEventListener('fetch',e=>{});")
    resp = make_response(js)
    resp.headers["Content-Type"] = "application/javascript"
    resp.headers["Service-Worker-Allowed"] = f"/ceo/{token}/"
    return _private(resp)


def _partner_template(token: str):
    """Return the template for a matching token, else None."""
    given = token or ""
    for env_name, template in _PARTNER_PAGES.values():
        expected = (os.environ.get(env_name) or "").strip()
        if len(expected) >= 16 and hmac.compare_digest(expected, given):
            return template
    return None


def _private(resp):
    resp.headers["Cache-Control"] = "no-store, private"
    resp.headers["X-Robots-Tag"] = "noindex, nofollow, noarchive"
    resp.headers["Referrer-Policy"] = "no-referrer"
    return resp


@bp.route("/partner/<token>")
def partner_page(token: str):
    template = _partner_template(token)
    if template is None:
        abort(404)
    return _private(make_response(render_template(template)))


@bp.route("/partner/<token>/record")
def partner_demo_record(token: str):
    """A freshly signed sample authorization record (demo key)."""
    if _partner_template(token) is None:
        abort(404)
    from sincor2.partner_demo import signed_demo_record

    return _private(jsonify(signed_demo_record()))


@bp.route("/partner/<token>/verify", methods=["POST"])
def partner_demo_verify(token: str):
    """Re-verify a posted record: payload hash, key id, both signatures."""
    if _partner_template(token) is None:
        abort(404)
    from sincor2.partner_demo import verify_record

    body = request.get_json(silent=True)
    if not isinstance(body, dict):
        return _private(jsonify({"ok": False, "error": "expected a JSON record"})), 400
    return _private(jsonify(verify_record(body)))


@bp.route("/partner/<token>/one-pager")
def partner_one_pager(token: str):
    """Token-gated download of the partner one-pager PDF."""
    if _partner_template(token) is None:
        abort(404)
    path = os.path.join(current_app.static_folder or "static",
                        "partner", "SINCOR_x_BlockchainIQ_one_pager.pdf")
    if not os.path.exists(path):
        abort(404)
    resp = send_file(path, mimetype="application/pdf", as_attachment=False,
                     download_name="SINCOR_x_BlockchainIQ_one_pager.pdf")
    resp.headers["Content-Disposition"] = (
        'inline; filename="SINCOR_x_BlockchainIQ_one_pager.pdf"')
    return _private(resp)


# Scope & Triage intake (founder directive 2026-12-17): four hard data
# points gate Court's calendar. A submission is stored as a sales_inquiry
# lead (the /contact pattern) with its triage class computed here and
# stored with it. No email is sent by this route; the response page
# carries the routing message. Only the QUALIFIED class is offered a
# live scope call, and that offer is Court's explicit design.
_TRIAGE_BUDGETS = ("3500+", "9500+", "not_approved")

_TRIAGE_MESSAGES = {
    "QUALIFIED": (
        "You qualify for a scope call.",
        "Your launch is close, your budget is approved, and you are the "
        "decision-maker. We reply within one business day to schedule a "
        "live scope call.",
    ),
    "ROUTED": (
        "Start with the free scanner.",
        "Based on your answers, the right first step is the free VENOM "
        "MCP Server Scanner, our self-serve flow. Your answers are on "
        "file, and you are on the written follow-up track as your launch "
        "gets closer.",
    ),
    "MIDDLE": (
        "We reply in writing.",
        "Your answers are on file. We reply in writing within one "
        "business day with the next step for your system.",
    ),
}


def _triage_class(launch: date, budget: str, decision_maker: str) -> str:
    """Classify one triage submission (Court's gate, 2026-12-17).

    QUALIFIED: launch within 28 days, budget approved, decision-maker.
    ROUTED: launch more than 60 days out, or no budget approved, or the
    submitter is not the decision-maker. MIDDLE: everything else.
    """
    days = (launch - date.today()).days
    if days <= 28 and budget in ("3500+", "9500+") and decision_maker == "yes":
        return "QUALIFIED"
    if days > 60 or budget == "not_approved" or decision_maker != "yes":
        return "ROUTED"
    return "MIDDLE"


@bp.route("/triage", methods=["GET", "POST"])
def triage_page():
    if request.method == "GET":
        return render_template("triage.html")
    name = (request.form.get("name") or "").strip()[:120]
    email = (request.form.get("email") or "").strip()[:254]
    repo = (request.form.get("repo") or "").strip()[:500]
    launch_raw = (request.form.get("launch_date") or "").strip()
    budget = (request.form.get("budget") or "").strip()
    decision_maker = (request.form.get("decision_maker") or "").strip().lower()
    notes = (request.form.get("notes") or "").strip()[:1000]
    try:
        launch = datetime.strptime(launch_raw, "%Y-%m-%d").date()
    except (TypeError, ValueError):
        launch = None
    try:
        from sincor2 import revenue_pipeline

        email_ok = bool(email) and revenue_pipeline.valid_email(email)
    except Exception:
        email_ok = "@" in email
    if (
        not name
        or not email_ok
        or not repo
        or launch is None
        or budget not in _TRIAGE_BUDGETS
        or decision_maker not in ("yes", "no")
    ):
        return render_template(
            "triage.html",
            error=(
                "Every field except the last one is required, the email "
                "must be a working address, and the launch date must be "
                "a real date."
            ),
        ), 400
    triage_class = _triage_class(launch, budget, decision_maker)
    detail = (
        f"[Triage — class: {triage_class}]\n"
        f"Repo or size: {repo}\n"
        f"Target Base mainnet launch: {launch_raw}\n"
        f"Budget approved: {budget}\n"
        f"Decision-maker: {decision_maker}\n"
        f"What we are looking at: {notes or '(not provided)'}"
    )[:4000]
    # Durable lead first, fail-safe like /contact: a storage problem
    # never blocks the visitor's routing answer.
    try:
        from sincor2 import lead_notify, revenue_pipeline

        lead_id, _err = revenue_pipeline.record_lead(
            "sales_inquiry",
            email,
            name=name,
            source="triage",
            detail=detail,
            meta={
                "triage_class": triage_class,
                "launch_date": launch_raw,
                "budget": budget,
                "decision_maker": decision_maker,
                "repo": repo,
            },
        )
        if lead_id:
            lead_notify.process_lead(lead_id)
    except Exception as exc:  # pragma: no cover - defensive
        logger.warning("[TRIAGE] lead capture failed: %s", exc)
    heading, body = _TRIAGE_MESSAGES[triage_class]
    return render_template(
        "triage.html",
        result_class=triage_class,
        result_heading=heading,
        result_body=body,
    )


# Friendly redirects for the section names people type directly. The nav
# links to the home-page anchors, but a bare /platform or /tokens used to 404.
@bp.route("/platform")
def platform_redirect():
    return redirect("/#platform")


@bp.route("/economy")
def economy_redirect():
    return redirect("/#tokens")


@bp.route("/tokens")
def tokens_redirect():
    return redirect("/#tokens")


@bp.route("/defi")
def defi_redirect():
    return redirect("/#defi")


# Permanent redirects for the URL variants people and directories
# actually type: the trailing-slash forms of the canonical pages.
# Each variant used to hard-404 (SEO audit 2026-12-25, finding A3).
# Deliberately absent: bare /partner. The token-gated share-by-link
# partner pages live under /partner/<token> and bare /partner must
# stay a plain 404 so the namespace is not revealed (see _PARTNER_PAGES
# above and tests/pytest/test_partner_pages.py); a redirect here would
# undo that and is the one audit item not implemented, on purpose.
@bp.route("/partners/")
def partners_slash_redirect():
    return redirect("/partners", code=301)


@bp.route("/products/")
def products_slash_redirect():
    return redirect("/products", code=301)


@bp.route("/products/<slug>/")
def product_detail_slash_redirect(slug):
    return redirect(f"/products/{slug}", code=301)


@bp.route("/store/")
def store_slash_redirect():
    return redirect("/store", code=301)


@bp.route("/store/<slug>/")
def store_product_slash_redirect(slug):
    return redirect(f"/store/{slug}", code=301)


@bp.route("/venom/")
def venom_slash_redirect():
    return redirect("/venom", code=301)


@bp.route("/antivenom/")
def antivenom_slash_redirect():
    return redirect("/antivenom", code=301)


@bp.route("/pricing/")
def pricing_slash_redirect():
    return redirect("/pricing", code=301)


@bp.route("/seal/")
def seal_slash_redirect():
    return redirect("/seal", code=301)


@bp.route("/marketplace/")
def marketplace_slash_redirect():
    return redirect("/marketplace", code=301)


@bp.route("/seal")
def seal_page():
    return render_template("seal.html")


@bp.route("/seal/check")
def seal_check_page():
    # Runnable SEAL envelope check: the page runs the production
    # authorization verifier (sincor2.onchain.fee_authorization)
    # against a demo envelope with Base Sepolia testnet values.
    # Signing uses demo keys derived from a public label; they hold
    # no funds and the verifier holds no execution path.
    from sincor2.seal_demo import demo_summary

    return render_template("seal_check.html", summary=demo_summary())


@bp.route("/seal/check/run", methods=["POST"])
@limiter.limit("30 per minute; 300 per hour")
def seal_check_run():
    # One run issues a fresh demo envelope and evaluates both preset
    # payments against it.  Pure verification: no broadcast, no funds.
    from sincor2.seal_demo import run_demo_checks

    return jsonify(run_demo_checks())


@bp.route("/blog")
def blog_index():
    # View-only blog: articles, updates, and press releases live as data
    # in sincor2.blog_posts (newest first). No comments, no forms.
    from sincor2.blog_posts import POSTS

    return render_template("blog_index.html", posts=POSTS)


@bp.route("/blog/<slug>")
def blog_post_page(slug):
    from flask import abort

    from sincor2.blog_posts import get_post

    post = get_post(slug)
    if post is None:
        abort(404)
    return render_template("blog_post.html", post=post)


@bp.route("/shield")
def shield_page():
    return render_template("shield.html", pool_stats=_pool_stats())


@bp.route("/axiom")
def axiom_page():
    return render_template("axiom.html")


@bp.route("/operator")
def operator_page():
    if not _is_admin_session():
        return redirect("/login?next=/operator")
    return render_template("operator_dashboard.html")


@bp.route("/sitemap")
def sitemap_page():
    return render_template("sitemap.html")


@bp.route("/api/px", methods=["POST"])
def pageview_beacon():
    """First-party pageview counter: no cookies, no IP, no query strings."""
    import json
    from datetime import datetime, timezone
    from pathlib import Path
    from flask import request
    from sincor2.data_paths import data_dir

    payload = request.get_json(silent=True) or {}
    path = str(payload.get("path") or "/")[:300]
    if not path.startswith("/"):
        path = "/"
    ref = str(payload.get("ref") or "")[:200]
    event = str(payload.get("event") or "pageview")
    if event not in ("pageview", "checkout_view", "checkout_success"):
        event = "pageview"
    row = {
        "t": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "event": event,
        "path": path.split("?")[0],
        "ref": ref,
    }
    target = Path(data_dir()) / "pageviews.jsonl"
    try:
        with open(target, "a", encoding="utf-8") as fh:
            fh.write(json.dumps(row, separators=(",", ":")) + "\n")
    except OSError:
        pass
    return ("", 204)


# Public pages listed in the machine-readable sitemap. Every path here is
# asserted against this app's route table by
# tests/pytest/test_sitemap_truth.py — do not add a path that does not
# resolve on the production app.
_SITEMAP_XML_PATHS = (
    "/", "/pricing", "/signup", "/contact", "/docs", "/whitepaper",
    "/products", "/products/starter", "/products/professional",
    "/products/enterprise", "/products/intel", "/products/report",
    "/agents", "/tasks", "/pool",
    "/catalog", "/agent-card", "/register-agent", "/toa", "/webbuilder",
    "/verticals/webbuilder",
    "/sinc", "/axiom", "/sin-airdrop", "/sinc/vs-agent-tokens", "/refer",
    "/x402-live", "/live", "/register", "/audit-express",
    "/terms", "/privacy", "/security", "/shield", "/sitemap", "/seal", "/seal/check", "/blog",
    "/blog/memory-protection", "/blog/agent-spend-mandate", "/store",
    "/store/venom-security-review", "/rewards", "/venom",
    "/venom/pilot", "/venom/flagship", "/venom/review", "/triage", "/refunds", "/marketplace",
    "/buy", "/earn", "/guides", "/launch/partners", "/pitch", "/scan",
    "/antivenom", "/partners",
    # Storefront product pages linked from /store (each returns 200).
    "/store/parahelion", "/store/avs-tranching", "/store/bridge-optimizer",
    "/store/clmm-manager", "/store/credit-underwriting",
    "/store/dao-governance-optimizer", "/store/defi-compliance-automation",
    "/store/defi-risk-mutual", "/store/delta-neutral-yield",
    "/store/dex-aggregator", "/store/flash-arbitrage-engine",
    "/store/intent-solver-dark-pool", "/store/lending-optimizer",
    "/store/mev-protection-capture", "/store/nftfi-liquidity-pools",
    "/store/options-protocol", "/store/perp-hedge-swarm",
    "/store/prediction-market-automation", "/store/rwa-vaults",
    "/store/self-improving-defi-os", "/store/stablecoin-yield-maximizer",
    "/store/structured-product-vaults", "/store/twamm-engine",
    "/store/vertical-swarms", "/store/yield-aggregator-vault",
)


@bp.route("/sitemap.xml")
def sitemap_xml():
    from flask import Response

    root = request.url_root.rstrip("/")
    # Deliberately NOT listed: the 32 /products/<slug> detail pages.
    # They are thin stubs and /store carries the overlapping catalog;
    # sitemap-listing them risks a quality drag (senior scope decision
    # 2026-12-25, revising SEO audit finding A1). Every path in
    # _SITEMAP_XML_PATHS is asserted against the route table by
    # tests/pytest/test_sitemap_truth.py.
    urls = "".join(
        f"<url><loc>{root}{path}</loc></url>" for path in _SITEMAP_XML_PATHS
    )
    body = (
        '<?xml version="1.0" encoding="UTF-8"?>\n'
        '<urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">'
        f"{urls}</urlset>"
    )
    return Response(body, mimetype="application/xml")


@bp.route("/products/starter")
def product_starter():
    return render_template("product_starter.html")


@bp.route("/products/professional")
def product_professional():
    return render_template("product_professional.html")


@bp.route("/products/enterprise")
def product_enterprise():
    return render_template("product_enterprise.html")


@bp.route("/products/intel")
def product_intel():
    return render_template("product_intel.html")


@bp.route("/products/report")
def product_report():
    return render_template("product_report.html")


# ---------------------------------------------------------------------------
# /products serves the SINCOR Education Center (founder order
# 2026-12-28: the products listing page is off, replaced by the
# education center). The slug sets below still route the individual
# /products/<slug> detail pages.
# ---------------------------------------------------------------------------

_PRODUCT_SLUGS = frozenset((
    "p01-yield-aggregator", "p02-clmm-manager", "p03-intent-dark-pool",
    "p04-mev-capture", "p05-defi-insurance", "p06-perp-dex",
    "p07-bridge-optimizer", "p08-rwa-vaults", "p09-dao-governance",
    "p10-flash-arbitrage", "p11-delta-neutral", "p12-twamm-engine",
    "p13-avs-restaking", "p14-prediction-markets", "p15-lending-optimizer",
    "p16-dex-aggregator", "p17-options-protocol", "p18-structured-products",
    "p19-credit-underwriting", "p20-compliance-automation", "p21-treasury-dao",
    "p22-stablecoin-yield", "p23-nftfi-pools", "p24-socialfi-revenue",
    "p25-agent-portfolio", "p26-defi-os",
))

# Observability / audit SKUs: live pages at templates/products/sku-*.html.
# Copy on each page is honest build-stage framing (private beta / service
# engagement) — none claims a live production deployment.
_SKU_SLUGS = frozenset((
    "sku-obs-01-agent-vitals", "sku-obs-02-agent-audit-trail",
    "sku-obs-03-drift-quality-watch", "sku-aud-01-agent-forensic-audit",
    "sku-aud-02-compliance-pack", "sku-obs-ent-enterprise-mesh",
))

_PRODUCT_SLUGS = _PRODUCT_SLUGS | _SKU_SLUGS


@bp.route("/products")
def products_suite():
    # The Education Center hub lives in templates/products.html; its
    # sections are the generated fragments under templates/education/
    # (sources: docs/education-center/, built by
    # tools/build_education_center.py).
    return render_template("products.html")


@bp.route("/products/<slug>")
def product_detail(slug):
    if slug not in _PRODUCT_SLUGS:
        from flask import abort
        abort(404)
    return render_template("products/%s.html" % slug)


@bp.route("/dashboards")
def dashboards_menu():
    if not (_is_admin_session() or session.get("user_email")):
        return redirect("/login?next=/dashboards")
    return render_template("dashboards_menu.html")


@bp.route("/toa")
def toa_page():
    return render_template("toa.html")


@bp.route("/register-agent")
def register_agent_page():
    return render_template("register_agent.html")


@bp.route("/agent-card")
def agent_card_page():
    return render_template("agent_card.html")

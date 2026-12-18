"""AntiVenom extension surfaces: product page, privacy page, activation.

  GET  /antivenom                    -> the extension product page (the
                                        Chrome Web Store homepage and
                                        support URL, and the pricing and
                                        checkout surface for paid tiers)
  GET  /antivenom/privacy            -> the extension privacy policy
  GET  /antivenom/activate           -> seat activation form
  POST /antivenom/activate           -> bind a seat, return the bound key
  POST /antivenom/admin/issue-license -> admin-gated license issue; the
                                        PayPal completion integration
                                        point (see below)

These routes sell and license the AntiVenom browser extension only.
The ANTIVENOM Sentinel / Warden / Apex subscriptions elsewhere on this
site are a separate monitoring service and are not touched here.

PayPal completion, stated exactly: this app's store checkout runs on
hosted PayPal payment links and plan subscribe URLs (see storefront.py);
there is no server-side PayPal capture callback in the app today, so
nothing here pretends one exists. The completion integration point is
sincor2.antivenom_licenses.issue_license_for_completed_order: when a
capture for an AntiVenom Extension catalog item is confirmed (by the
future capture callback, or by the operator recording a confirmed
order), the caller passes the catalog record, quantity, billing
period, cohort, and buyer email, and the buyer is surfaced the returned
unbound key on the confirmation page or receipt. The admin-gated route
below is that callable point today; it takes the same inputs and
returns the issued key as JSON.
"""
from __future__ import annotations

from flask import Blueprint, jsonify, render_template, request

from sincor2 import antivenom_licenses as licenses
from sincor2 import storefront
from sincor2.admin_api_key import (
    admin_key_rate_limit_response,
    check_admin_header_key,
    record_failed_admin_key_attempt,
)

antivenom_bp = Blueprint("antivenom", __name__)

_EXTENSION_SLUGS = (
    "antivenom-extension-solo-pro",
    "antivenom-extension-team-pro",
    "antivenom-extension-enterprise",
)

_PRICE_LINES = {
    "antivenom-extension-solo-pro": (
        "5 dollars per device per month, billed annually at 60 dollars per year. "
        "Monthly billing: 6 dollars per device."
    ),
    "antivenom-extension-team-pro": (
        "8 dollars per device per month, billed annually at 96 dollars per device "
        "per year. Monthly billing: 10 dollars per device. 3 device minimum."
    ),
    "antivenom-extension-enterprise": (
        "From 499 dollars per month for up to 100 devices. 999 dollars per month "
        "up to 500 devices. 2,499 dollars per month up to 2,000 devices. Annual agreement."
    ),
}


def _tier_views() -> list[dict]:
    views = []
    for slug in _EXTENSION_SLUGS:
        product = storefront.get_product(slug)
        if product is None:
            continue
        views.append(
            {
                "name": product["name"],
                "price_line": _PRICE_LINES[slug],
                "blurb": product["blurb"],
                "includes": product.get("includes", ()),
                "options": storefront.checkout_options(product),
            }
        )
    return views


@antivenom_bp.get("/antivenom")
def antivenom_product_page():
    return render_template("antivenom.html", tiers=_tier_views())


@antivenom_bp.get("/antivenom/privacy")
def antivenom_privacy_page():
    return render_template("antivenom_privacy.html")


@antivenom_bp.get("/antivenom/activate")
def antivenom_activate_form():
    return render_template("antivenom_activate.html", bound_key=None, payload=None, error=None)


@antivenom_bp.post("/antivenom/activate")
def antivenom_activate_submit():
    key = (request.form.get("license_key") or "").strip()
    fingerprint = (request.form.get("fingerprint_code") or "").strip()
    try:
        bound_key = licenses.bind_seat(key, fingerprint)
        payload = licenses.verify_license_key(bound_key)
    except licenses.LicenseError as exc:
        return (
            render_template(
                "antivenom_activate.html", bound_key=None, payload=None, error=str(exc)
            ),
            400,
        )
    return render_template(
        "antivenom_activate.html", bound_key=bound_key, payload=payload, error=None
    )


@antivenom_bp.post("/antivenom/admin/issue-license")
def antivenom_admin_issue_license():
    """Issue an unbound license for a confirmed AntiVenom purchase.

    Admin-key gated (X-Admin-Key), mirroring /store/admin/token. Body
    (JSON): product (catalog slug), quantity, billing_period ("annual"
    or "monthly"), price_variant (checkout cohort, optional), and
    buyer_email (for recovery reissue, optional). This is the callable
    PayPal completion integration point described in the module
    docstring: a confirmed capture for an AntiVenom Extension item is
    recorded by calling this route (today) or
    antivenom_licenses.issue_license_for_completed_order directly (from
    a future in-app capture callback).
    """
    if not check_admin_header_key(request.headers.get("X-Admin-Key", "")):
        if record_failed_admin_key_attempt(request.remote_addr or ""):
            return admin_key_rate_limit_response()
        return jsonify({"error": "admin key required"}), 403
    data = request.get_json(silent=True) or {}
    slug = (data.get("product") or "").strip()
    product = storefront.get_product(slug)
    if product is None or licenses.tier_for_catalog_product(product) is None:
        return jsonify({"error": "unknown AntiVenom Extension product"}), 400
    try:
        quantity = int(data.get("quantity") or 1)
    except (TypeError, ValueError):
        return jsonify({"error": "quantity must be an integer"}), 400
    billing_period = (data.get("billing_period") or "annual").strip().lower()
    if billing_period not in ("annual", "monthly"):
        return jsonify({"error": "billing_period must be 'annual' or 'monthly'"}), 400
    try:
        key = licenses.issue_license_for_completed_order(
            product,
            quantity=quantity,
            billing_period=billing_period,
            price_variant=(data.get("price_variant") or None),
            buyer_email=(data.get("buyer_email") or None),
        )
    except licenses.LicenseError as exc:
        return jsonify({"error": str(exc)}), 400
    payload = licenses.verify_license_key(key)
    return jsonify({"license_key": key, "payload": payload}), 201

"""B2B checkout gate — billing profile, Iowa exemption, then the rail.

Every payment button goes through here first. The gate collects the legal
business name and address, decides the jurisdiction, optionally records a
digital Iowa Form 31-014 for the commercial-enterprise exemption, and only
then hands off to PayPal (or shows the USDC fallback).
"""
from __future__ import annotations

from flask import Blueprint, abort, redirect, render_template, request, session

from sincor2 import billing_tax, paypal_checkout

checkout_bp = Blueprint("checkout", __name__)


def _resource(resource_id: str) -> dict:
    resource = paypal_checkout.resolve_resource(resource_id)
    if not resource:
        abort(404)
    return resource


def _prefill() -> dict:
    return {
        "email": session.get("user_email", ""),
        "legal_business_name": "",
        "street_address": "",
        "city": "",
        "state": "IA",
        "postal_code": "",
        "country": "US",
    }


@checkout_bp.get("/checkout/<resource_id>")
def checkout_page(resource_id: str):
    resource = _resource(resource_id)
    profile_id = session.get("billing_profile_id")
    profile = billing_tax.get_profile(profile_id) if profile_id else None
    totals = None
    if profile:
        try:
            totals = billing_tax.calculate_totals(profile["id"], resource["amount_cents"], sku=resource.get("sku"))
        except billing_tax.BillingError:
            profile = None
    return render_template(
        "checkout.html",
        resource=resource,
        profile=profile,
        totals=totals,
        form=profile or _prefill(),
        error=None,
        paypal_enabled=paypal_checkout.is_configured(),
        tax_note=billing_tax.checkout_note(),
        attestation_text=billing_tax.ATTESTATION_TEXT,
        business_types=billing_tax.BUSINESS_TYPES,
        tax_id_types=billing_tax.TAX_ID_TYPES,
    )


@checkout_bp.post("/checkout/<resource_id>")
def checkout_submit(resource_id: str):
    resource = _resource(resource_id)
    form = request.form
    try:
        profile = billing_tax.save_profile(
            email=form.get("email", ""),
            legal_business_name=form.get("legal_business_name", ""),
            street_address=form.get("street_address", ""),
            city=form.get("city", ""),
            state=form.get("state", ""),
            postal_code=form.get("postal_code", ""),
            country=form.get("country", "US"),
            account_id=session.get("account_id"),
            profile_id=session.get("billing_profile_id"),
        )
        if form.get("claim_exemption") == "on":
            billing_tax.save_certificate(
                profile["id"],
                purchaser_legal_name=form.get("purchaser_legal_name") or profile["legal_business_name"],
                purchaser_dba=form.get("purchaser_dba", ""),
                purchaser_address=form.get("purchaser_address")
                or f"{profile['street_address']}, {profile['city']}, {profile['state']} {profile['postal_code']}",
                tax_id_type=form.get("tax_id_type", ""),
                tax_id_number=form.get("tax_id_number", ""),
                business_type=form.get("business_type", ""),
                product_description=form.get("product_description", "Enterprise Software License / SaaS"),
                certificate_scope=form.get("certificate_scope", "blanket"),
                authorized_signer_name=form.get("authorized_signer_name", ""),
                authorized_signer_title=form.get("authorized_signer_title", ""),
                attestation_accepted=form.get("attestation") == "on",
                signer_ip_address=request.remote_addr or "",
            )
            profile = billing_tax.get_profile(profile["id"])
        session["billing_profile_id"] = profile["id"]
        # Partner referral attribution (Dec 27, 2026): a code entered
        # at checkout is bound to the order when the PayPal order is
        # created; the first code entered governs.
        partner_code = (form.get("partner_code") or "").strip().upper()
        if partner_code and not session.get("partner_code"):
            session["partner_code"] = partner_code
    except billing_tax.BillingError as exc:
        return (
            render_template(
                "checkout.html",
                resource=resource,
                profile=None,
                totals=None,
                form=form,
                error=str(exc),
                paypal_enabled=paypal_checkout.is_configured(),
                tax_note=billing_tax.checkout_note(),
                attestation_text=billing_tax.ATTESTATION_TEXT,
                business_types=billing_tax.BUSINESS_TYPES,
                tax_id_types=billing_tax.TAX_ID_TYPES,
            ),
            400,
        )

    totals = billing_tax.calculate_totals(profile["id"], resource["amount_cents"], sku=resource.get("sku"))
    if paypal_checkout.is_configured():
        return redirect(f"/paypal/buy/{resource_id}", code=303)
    return render_template(
        "checkout.html",
        resource=resource,
        profile=profile,
        totals=totals,
        form=form,
        error=None,
        paypal_enabled=False,
        tax_note=billing_tax.checkout_note(),
        attestation_text=billing_tax.ATTESTATION_TEXT,
        business_types=billing_tax.BUSINESS_TYPES,
        tax_id_types=billing_tax.TAX_ID_TYPES,
    )

"""Checkout gate routes: billing profile, tax display, Form 31-014 submission."""
from __future__ import annotations

from pathlib import Path

import pytest
from flask import Flask

from sincor2.blueprints.checkout import checkout_bp

TEMPLATES = Path(__file__).resolve().parents[2] / "templates"

BASE_FORM = {
    "email": "buyer@example.com",
    "legal_business_name": "Clinton Dental LLC",
    "street_address": "100 Main St",
    "city": "Clinton",
    "state": "IA",
    "postal_code": "52732",
    "country": "US",
}

EXEMPT_FORM = {
    **BASE_FORM,
    "claim_exemption": "on",
    "purchaser_legal_name": "Clinton Dental LLC",
    "purchaser_address": "100 Main St, Clinton, IA 52732",
    "tax_id_type": "FEIN",
    "tax_id_number": "12-3456789",
    "business_type": "LLC",
    "product_description": "Enterprise Software License / SaaS",
    "certificate_scope": "blanket",
    "authorized_signer_name": "Court Jansma",
    "authorized_signer_title": "Owner",
    "attestation": "on",
}


@pytest.fixture
def app(tmp_path, monkeypatch):
    from sincor2 import billing_tax

    monkeypatch.setenv("SINCOR_BILLING_DB", str(tmp_path / "billing.db"))
    monkeypatch.setenv("SINCOR_TAX_ID_KEY", billing_tax.keygen())
    monkeypatch.setenv("SINCOR_IA_LOCAL_RATE", "0.01")
    monkeypatch.setenv("SINCOR_TAX_ENABLED", "true")
    monkeypatch.delenv("TAXJAR_API_KEY", raising=False)
    monkeypatch.delenv("PAYPAL_REST_API_ID", raising=False)
    monkeypatch.delenv("PAYPAL_REST_API_SECRET", raising=False)
    billing_tax.init_db()

    flask_app = Flask(__name__, template_folder=str(TEMPLATES))
    flask_app.secret_key = "test-secret"
    flask_app.register_blueprint(checkout_bp)
    flask_app.config["TESTING"] = True
    return flask_app, billing_tax


def test_checkout_page_renders(app):
    flask_app, _ = app
    html = flask_app.test_client().get("/checkout/rail-pack-webbuilder_site").get_data(as_text=True)
    assert "Billing details" in html
    assert "WebBuilder Site" in html
    assert "Iowa exemption" in html


def test_unknown_resource_is_404(app):
    flask_app, _ = app
    assert flask_app.test_client().get("/checkout/rail-pack-nope").status_code == 404


def test_taxable_submission_saves_profile_and_shows_tax(app):
    flask_app, billing_tax = app
    client = flask_app.test_client()
    resp = client.post("/checkout/rail-sub-starter", data=BASE_FORM)
    assert resp.status_code == 200
    html = resp.get_data(as_text=True)
    assert "Iowa sales tax" in html
    assert "20.79" in html

    with client.session_transaction() as sess:
        profile = billing_tax.get_profile(sess["billing_profile_id"])
    assert profile["tax_status"] == "taxable"
    totals = billing_tax.calculate_totals(profile["id"], 29700, sku="starter")
    assert totals["tax_cents"] == 2079


def test_service_pack_is_not_taxable(app):
    flask_app, billing_tax = app
    client = flask_app.test_client()
    resp = client.post("/checkout/rail-pack-webbuilder_site", data=BASE_FORM)
    assert resp.status_code == 200
    html = resp.get_data(as_text=True)
    assert "34.79" not in html
    assert "service (not taxable)" in html
    with client.session_transaction() as sess:
        profile = billing_tax.get_profile(sess["billing_profile_id"])
    totals = billing_tax.calculate_totals(profile["id"], 49700, sku="webbuilder_site")
    assert totals["tax_cents"] == 0
    assert totals["taxability"] == "service"


def test_exempt_submission_creates_certificate_and_zero_tax(app):
    flask_app, billing_tax = app
    client = flask_app.test_client()
    resp = client.post("/checkout/rail-pack-webbuilder_site", data=EXEMPT_FORM)
    assert resp.status_code == 200
    html = resp.get_data(as_text=True)
    assert "exempt" in html.lower()
    assert "34.79" not in html

    with client.session_transaction() as sess:
        profile = billing_tax.get_profile(sess["billing_profile_id"])
    assert profile["tax_status"] == "exempt_verified"
    cert = billing_tax.get_certificate(profile["active_exemption_id"])
    assert cert["tax_id_last4"] == "6789"
    assert cert["attestation_text_version"] == "IA-31-014-v1"
    totals = billing_tax.calculate_totals(profile["id"], 49700)
    assert totals["tax_cents"] == 0


def test_exemption_without_attestation_is_rejected(app):
    flask_app, _ = app
    form = dict(EXEMPT_FORM)
    form.pop("attestation")
    resp = flask_app.test_client().post("/checkout/rail-pack-webbuilder_site", data=form)
    assert resp.status_code == 400
    assert "attestation" in resp.get_data(as_text=True).lower()


def test_invalid_state_is_rejected(app):
    flask_app, _ = app
    form = dict(BASE_FORM, state="IOWA")
    resp = flask_app.test_client().post("/checkout/rail-pack-webbuilder_site", data=form)
    assert resp.status_code == 400
    assert "two-letter" in resp.get_data(as_text=True)


def test_configured_paypal_redirects_to_rail(app, monkeypatch):
    flask_app, _ = app
    monkeypatch.setenv("PAYPAL_REST_API_ID", "cid")
    monkeypatch.setenv("PAYPAL_REST_API_SECRET", "secret")
    resp = flask_app.test_client().post("/checkout/rail-pack-webbuilder_site", data=BASE_FORM)
    assert resp.status_code == 303
    assert resp.headers["Location"] == "/paypal/buy/rail-pack-webbuilder_site"


def test_registration_pending_charges_no_tax(app, monkeypatch):
    flask_app, billing_tax = app
    monkeypatch.setenv("SINCOR_TAX_ENABLED", "false")
    client = flask_app.test_client()
    resp = client.post("/checkout/rail-pack-webbuilder_site", data=BASE_FORM)
    assert resp.status_code == 200
    html = resp.get_data(as_text=True)
    assert "registration is in progress" in html
    with client.session_transaction() as sess:
        totals = billing_tax.calculate_totals(sess["billing_profile_id"], 49700)
    assert totals["tax_cents"] == 0

"""Contract-first SKUs: the primary CTA is the /contact form, not mailto.

mailto links die on devices with no configured mail app. Every invoice /
meeting option therefore links to /contact?intent=...&product=... and the
seller's mailto stays as a secondary link. The contact route stores the
request as a lead with the product context attached.
"""
from __future__ import annotations

import pytest

from sincor2 import revenue_pipeline as rp

INVOICE_SLUGS = [
    "yield-aggregator-vault",
    "credit-underwriting",
    "intent-solver-dark-pool",
    "lending-optimizer",
    "options-protocol",
    "self-improving-defi-os",
]


@pytest.fixture()
def client(tmp_path, monkeypatch):
    monkeypatch.setenv("SINCOR_DATA_DIR", str(tmp_path / "rp"))
    monkeypatch.delenv("RESEND_API_KEY", raising=False)
    rp.reset_rate_limiter()
    from sincor2.mvp_app import app

    app.config.update(TESTING=True)
    return app.test_client()


def test_invoice_pages_primary_cta_is_the_form(client):
    for slug in INVOICE_SLUGS:
        body = client.get(f"/store/{slug}").get_data(as_text=True)
        assert f"/contact?intent=invoice&amp;product={slug}" in body, slug
        # Secondary mailto link is kept for people who prefer email.
        assert "mailto:court@getsincor.com" in body, slug
        assert "paypal.com" not in body.lower(), slug


def test_parahelion_primary_cta_is_meeting_form(client):
    body = client.get("/store/parahelion").get_data(as_text=True)
    assert "/contact?intent=meeting&amp;product=parahelion" in body
    assert "mailto:court@getsincor.com?subject=Parahelion" in body


def test_contact_get_shows_invoice_context_and_prefill(client):
    body = client.get("/contact?intent=invoice&product=yield-aggregator-vault").get_data(as_text=True)
    assert "Invoice request — Yield Aggregator Vault (P21)" in body
    assert 'name="intent" value="invoice"' in body
    assert 'name="product" value="yield-aggregator-vault"' in body
    assert "I&#39;d like to request an invoice for Yield Aggregator Vault (P21)." in body


def test_contact_get_ignores_unknown_intent_or_product(client):
    body = client.get("/contact?intent=hack&product=nope").get_data(as_text=True)
    assert "Requesting:" not in body
    assert 'name="intent"' not in body


def test_contact_post_stores_invoice_request_as_lead(client):
    resp = client.post(
        "/contact",
        data={
            "intent": "invoice",
            "product": "yield-aggregator-vault",
            "name": "Buyer",
            "email": "buyer@fund.io",
            "message": "Please send terms.",
        },
    )
    assert resp.status_code == 302
    assert "intent=invoice" in resp.headers["Location"]
    leads = rp.list_leads(50) if hasattr(rp, "list_leads") else []
    row = [le for le in leads if le.get("email") == "buyer@fund.io"]
    assert row, "lead not stored"
    assert row[0]["source"] == "invoice_request"
    assert "[Invoice request — Yield Aggregator Vault (P21)]" in row[0]["detail"]
    assert "Please send terms." in row[0]["detail"]


def test_contact_post_meeting_request_source(client):
    client.post(
        "/contact",
        data={
            "intent": "meeting",
            "product": "parahelion",
            "email": "buyer@fund.io",
            "message": "Book a call.",
        },
    )
    leads = rp.list_leads(50) if hasattr(rp, "list_leads") else []
    row = [le for le in leads if le.get("email") == "buyer@fund.io"]
    assert row and row[0]["source"] == "meeting_request"
    assert row[0]["detail"].startswith("[Meeting request — ")


def test_plain_contact_still_stores_with_contact_source(client):
    client.post("/contact", data={"email": "x@fund.io", "message": "Hello."})
    leads = rp.list_leads(50) if hasattr(rp, "list_leads") else []
    row = [le for le in leads if le.get("email") == "x@fund.io"]
    assert row and row[0]["source"] == "contact"

"""Public offers must lead with PayPal checkout when it is configured."""
from __future__ import annotations

import pytest


@pytest.fixture(scope="module")
def app():
    from sincor2.mvp_app import app as flask_app

    flask_app.config.update(TESTING=True)
    return flask_app


@pytest.fixture()
def client(app):
    return app.test_client()


def _configure_paypal(monkeypatch):
    monkeypatch.setenv("PAYPAL_REST_API_ID", "test-client-id")
    monkeypatch.setenv("PAYPAL_REST_API_SECRET", "test-secret")


def test_pricing_uses_checkout_when_paypal_configured(client, monkeypatch):
    _configure_paypal(monkeypatch)
    html = client.get("/pricing").get_data(as_text=True)
    assert "/checkout/rail-pack-webbuilder_site" in html
    assert "/checkout/rail-sub-professional" in html
    assert "or pay with USDC on Base" in html


def test_pricing_falls_back_to_x402_without_paypal(client, monkeypatch):
    monkeypatch.delenv("PAYPAL_REST_API_ID", raising=False)
    monkeypatch.delenv("PAYPAL_REST_API_SECRET", raising=False)
    html = client.get("/pricing").get_data(as_text=True)
    assert "/checkout/rail-" not in html
    assert "/rail/pay/rail-pack-webbuilder_site" in html


def test_refunds_page(client):
    resp = client.get("/refunds")
    assert resp.status_code == 200
    html = resp.get_data(as_text=True)
    assert "Refund Policy" in html
    assert "court@getsincor.com" in html


def test_venom_pilot_page(client, monkeypatch):
    _configure_paypal(monkeypatch)
    resp = client.get("/venom/pilot")
    assert resp.status_code == 200
    html = resp.get_data(as_text=True)
    assert "14 days. $3,500." in html
    assert "paypal.com/ncp/payment/KDEQPUQKQH46W" in html
    assert "/checkout/rail-pack-venom_pilot" in html
    # The B2B button must open a working page, not a 404.
    assert client.get("/checkout/rail-pack-venom_pilot").status_code == 200
    # Bare SKU links already in the wild resolve to the canonical id.
    alias = client.get("/checkout/venom_pilot")
    assert alias.status_code == 200


def test_section_redirects(client):
    assert client.get("/platform").headers["Location"] == "/#platform"
    assert client.get("/tokens").headers["Location"] == "/#tokens"
    assert client.get("/defi").headers["Location"] == "/#defi"


def test_sitemap_lists_new_pages(client):
    xml = client.get("/sitemap.xml").get_data(as_text=True)
    for path in ("/refunds", "/venom/pilot", "/store", "/venom"):
        assert f"<loc>http://localhost{path}</loc>" in xml


def test_pageview_beacon_records_checkout_event(client, monkeypatch, tmp_path):
    monkeypatch.setenv("SINCOR_DATA_DIR", str(tmp_path))
    resp = client.post("/api/px", json={"event": "checkout_view", "path": "/checkout/rail-pack-venom_pilot?x=1", "ref": "google.com"})
    assert resp.status_code == 204
    lines = (tmp_path / "pageviews.jsonl").read_text().strip().splitlines()
    assert len(lines) == 1
    assert '"event":"checkout_view"' in lines[0]
    assert '"path":"/checkout/rail-pack-venom_pilot"' in lines[0]


def test_taxable_sku_is_blocked_on_usdc_page_when_tax_enabled(client, monkeypatch):
    monkeypatch.setenv("SINCOR_TAX_ENABLED", "true")
    resp = client.get("/rail/pay/rail-sub-starter")
    assert resp.status_code == 409
    assert "billing address" in resp.get_data(as_text=True)


def test_service_sku_still_reaches_usdc_page(client, monkeypatch):
    monkeypatch.setenv("SINCOR_TAX_ENABLED", "true")
    resp = client.get("/rail/pay/rail-pack-venom_pilot")
    assert resp.status_code == 200

"""VENOM Payment Security Review ($497) — the fast-yes on-ramp to the Pilot.

Court directive 2026-12-23: a $497 offer credited toward the VENOM Pilot so
a warm buyer can say yes without a call. The SKU must ride the same rail
as every other pack (server-side price, x402 resource, Iowa service tax
class) and the page must lead with a working checkout.
"""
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


def test_sku_price_and_module():
    import sincor2.rail_routes as rr

    sku = rr.PACK_SKUS["venom_review"]
    assert sku["price_cents"] == 49700
    assert sku["module"] == "verticals/security"


def test_sku_is_iowa_service_not_taxable():
    from sincor2.billing_tax import taxability_for

    assert taxability_for("venom_review") == "service"


def test_x402_resource_matches_price():
    import sincor2.x402_payments as x402

    res = x402.get_resource("rail-pack-venom_review")
    assert res is not None
    assert float(res["amount_usdc"]) == 497.0


def test_paypal_resource_resolves_server_price():
    from sincor2 import paypal_checkout

    res = paypal_checkout.resolve_resource("rail-pack-venom_review")
    assert res is not None
    assert res["amount_cents"] == 49700
    assert res["name"] == "VENOM Payment Security Review"


def test_page_renders_with_checkout(client, monkeypatch):
    _configure_paypal(monkeypatch)
    resp = client.get("/venom/review")
    assert resp.status_code == 200
    html = resp.get_data(as_text=True)
    assert "$497" in html
    assert "/checkout/rail-pack-venom_review" in html
    assert client.get("/checkout/rail-pack-venom_review").status_code == 200
    assert "credited toward the VENOM Pilot" in html


def test_page_never_shows_dead_button_without_paypal(client, monkeypatch):
    monkeypatch.delenv("PAYPAL_REST_API_ID", raising=False)
    monkeypatch.delenv("PAYPAL_REST_API_SECRET", raising=False)
    html = client.get("/venom/review").get_data(as_text=True)
    assert "/checkout/rail-" not in html
    assert "/rail/pay/rail-pack-venom_review" in html


def test_pilot_page_links_review(client):
    assert 'href="/venom/review"' in client.get("/venom/pilot").get_data(as_text=True)

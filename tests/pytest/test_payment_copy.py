"""Public pages must describe the rails that exist: USDC on Base and PayPal.

Stripe is not integrated by owner decision (2026-12-11), and PayPal's own
checkout covers cards, Apple Pay, Venmo, and crypto balances. The site must
not advertise Stripe, a Stripe connect flow, or a credit-card requirement
that no rail can meet.
"""
from __future__ import annotations

import os

import pytest


@pytest.fixture(scope="module")
def mvp_app_obj(tmp_path_factory):
    tmp = tmp_path_factory.mktemp("mvp-payment-copy")
    os.environ["ORDERS_DB_PATH"] = str(tmp / "orders.db")
    os.environ["SINCOR_REVENUE_DB"] = str(tmp / "revenue.db")
    os.environ["SINCOR_DATA_DIR"] = str(tmp / "data")
    from sincor2.mvp_app import app as mvp_app

    mvp_app.config["TESTING"] = True
    return mvp_app


PUBLIC_PAGES = ("/buy", "/pricing", "/guides", "/sitemap", "/verticals/webbuilder")


@pytest.mark.parametrize("path", PUBLIC_PAGES)
def test_public_pages_do_not_advertise_stripe(mvp_app_obj, path):
    resp = mvp_app_obj.test_client().get(path)
    assert resp.status_code == 200, path
    body = resp.get_data(as_text=True).lower()
    assert "stripe" not in body, path
    assert "credit card required" not in body, path


@pytest.mark.parametrize("path", ("/pricing", "/guides"))
def test_paypal_is_named_where_checkout_is_explained(mvp_app_obj, path):
    body = mvp_app_obj.test_client().get(path).get_data(as_text=True)
    assert "PayPal" in body, path

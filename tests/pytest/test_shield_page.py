"""SINCOR Protection Shield page tests.

/shield serves the Shield landing page (templates/shield.html):
the five layer governance system, the Pilot and Shield packages,
and the price ladder, with checkout through the live PayPal link.
These tests pin the route, the approved copy, and the honesty
markers the page carries.
"""
from __future__ import annotations

import re

import pytest


@pytest.fixture(scope="module")
def client():
    from sincor2.mvp_app import app

    app.config.update(TESTING=True)
    return app.test_client()


@pytest.fixture(scope="module")
def shield_html(client):
    resp = client.get("/shield")
    assert resp.status_code == 200
    return resp.get_data(as_text=True)


def test_shield_page_serves(client):
    resp = client.get("/shield")
    assert resp.status_code == 200
    assert "SINCOR Protection Shield" in resp.get_data(as_text=True)


def test_shield_page_has_buy_link(shield_html):
    assert "https://www.paypal.com/ncp/payment/BML4YVGHRTSRC" in shield_html


def test_shield_page_has_prices(shield_html):
    assert "$19,500" in shield_html
    assert "$3,500" in shield_html
    assert "$9,500" in shield_html


def test_shield_page_has_no_retired_prices(shield_html):
    assert "15,000" not in shield_html
    assert "$33,000" not in shield_html
    assert "$50,000" not in shield_html


def test_shield_page_parahelion_and_ask_now(shield_html):
    assert "Parahelion" in shield_html
    assert "Ask now" in shield_html


def test_shield_page_canonical_and_social_meta(shield_html):
    assert "https://getsincor.com/shield" in shield_html
    assert 'property="og:title"' in shield_html
    assert 'name="twitter:card"' in shield_html


def test_shield_page_honesty_pins(shield_html):
    assert "shadow mode" in shield_html
    assert "FIPS 203" in shield_html
    assert "13 passing tests" in shield_html
    # Founder order 2026-12-10: the settlement count is computed live
    # from the bounty pool ledger, never hardcoded — this pin used to
    # assert the stale literal "302 verified settlements". The exact
    # value against a known pool state is pinned in
    # test_live_pool_numbers.py.
    assert re.search(
        r'data-pool-stat="settlements_executed">[\d,]*</span>'
        r" verified settlements", shield_html)


def test_shield_page_has_no_em_or_en_dash(shield_html):
    assert "—" not in shield_html
    assert "–" not in shield_html


def test_shield_page_has_no_brief(shield_html):
    assert not re.search(r"\bbrief\b", shield_html, re.IGNORECASE)


def test_shield_page_pilot_checkout_is_buyable(shield_html):
    # Panel fix (Sales): Pilot CTAs must land on the live Pilot checkout,
    # not the platform /buy page, which carries no Pilot offer.
    assert "https://www.paypal.com/ncp/payment/KDEQPUQKQH46W" in shield_html


def test_shield_page_no_operational_timing_detail(shield_html):
    # Panel fix (Security): no operational refresh-window detail.
    assert "48 hour" not in shield_html


def test_shield_page_layer_headings_carry_names(shield_html):
    # Panel fix (Marketing): layer headings carry their layer names.
    for name in (
        "Law and Directives",
        "Records and Retention",
        "Controls",
        "Review Panels",
        "Evidence",
    ):
        assert name in shield_html

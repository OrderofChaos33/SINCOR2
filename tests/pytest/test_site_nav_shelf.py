"""Site navigation shelf tests (founder fix, 2026-12-11).

Every public page must carry the shared site navigation whose links
cover the full public shelf — VENOM first, then Shield, SEAL, Store,
Marketplace, Products, Pricing, Blog, Live — in the desktop bar, the
mobile hamburger dropdown (same .sp-links block), and the footer.
Before this fix the shared nav had no /venom, /shield, or /seal link
at all, and /venom, /shield, /seal, /pricing, and /toa carried no
site navigation, so the flagship product was unreachable from the
homepage menu.
"""
from __future__ import annotations

import re

import pytest

SHELF = [
    "/venom",
    "/shield",
    "/seal",
    "/store",
    "/marketplace",
    "/products",
    "/pricing",
    "/blog",
    "/live",
]

# route -> footer must also carry the full shelf
PAGES = [
    "/?inner=1",  # homepage, bypassing the genesis gate deterministically
    "/venom",
    "/shield",
    "/seal",
    "/store",
    "/marketplace",
    "/blog",
    "/pricing",
    "/products",
    "/live",
    "/toa",
    "/products/p01-yield-aggregator",
]


@pytest.fixture(scope="module")
def client():
    from sincor2.mvp_app import app

    app.config.update(TESTING=True)
    return app.test_client()


def _nav_block(html: str) -> str:
    m = re.search(r'<nav class="sp-nav">.*?</nav>', html, re.S)
    assert m, "shared sp-nav block missing"
    return m.group(0)


def _footer_block(html: str) -> str:
    blocks = re.findall(r"<footer.*?</footer>", html, re.S)
    assert blocks, "footer missing"
    return blocks[-1]


def _hrefs(block: str) -> set:
    return set(re.findall(r'href="([^"]+)"', block))


@pytest.mark.parametrize("route", PAGES)
def test_page_nav_links_full_shelf(client, route):
    resp = client.get(route)
    assert resp.status_code == 200, route
    html = resp.get_data(as_text=True)
    nav = _nav_block(html)
    hrefs = _hrefs(nav)
    for target in SHELF:
        assert target in hrefs, f"{route} nav missing {target}"
    # VENOM is the flagship: it leads the shelf links.
    assert nav.index('href="/venom"') < nav.index('href="/shield"') < nav.index(
        'href="/seal"'
    ), f"{route} nav: venom/shield/seal out of order"


@pytest.mark.parametrize("route", PAGES)
def test_page_nav_has_mobile_toggle(client, route):
    resp = client.get(route)
    assert resp.status_code == 200, route
    html = resp.get_data(as_text=True)
    # Exactly one of each: a duplicated nav partial would duplicate the
    # IDs and break the toggle wiring.
    assert html.count('<nav class="sp-nav">') == 1, f"{route}: sp-nav count != 1"
    assert html.count('id="sp-nav-toggle"') == 1, f"{route}: toggle count != 1"
    assert html.count('id="sp-nav-links"') == 1, f"{route}: links count != 1"
    # The toggle wiring ships with the shared nav partial.
    assert "sp-nav-toggle" in html and "classList.toggle('open')" in html, (
        f"{route}: toggle script missing"
    )


@pytest.mark.parametrize("route", PAGES)
def test_page_footer_links_full_shelf(client, route):
    resp = client.get(route)
    assert resp.status_code == 200, route
    html = resp.get_data(as_text=True)
    hrefs = _hrefs(_footer_block(html))
    for target in SHELF:
        assert target in hrefs, f"{route} footer missing {target}"

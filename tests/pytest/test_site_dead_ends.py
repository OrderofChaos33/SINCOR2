"""Site dead-end regression tests (founder re-audit, 2026-12-12).

The founder's own audit of the live site found:
  * /platform, /economy, /defi, /tokens returned 404,
  * /refunds returned 404,
  * the sitemap contained a single URL.

At main 548c89ab the section redirects and a /refunds page already
existed in the repo, but the /refunds page stated refund terms that do
not exist in the Terms of Service (full refunds, unused-portion
refunds, a 7-day download window, a 2-business-day acknowledgement)
and the sitemap still listed /dashboard (a login redirect, not a
public page) while omitting real public pages. These tests pin the
fixed state against the production app (sincor2.mvp_app):

  * the four section paths resolve (redirect to a homepage anchor
    that exists) and no internal link on any rendered public page 404s;
  * /refunds states exactly the Terms section 8 policy (14 days,
    court@getsincor.com, order ID + reason, 5-10 business days,
    delivered products at SINCOR's reasonable discretion, on-chain
    refunds to the paying wallet) and none of the invented terms;
  * /sitemap.xml lists only public pages that return 200, including
    /refunds and the storefront product pages, and not /dashboard.
"""
from __future__ import annotations

import re
from urllib.parse import urlparse

import pytest

SECTION_REDIRECTS = {
    "/platform": "/#platform",
    "/economy": "/#tokens",
    "/tokens": "/#tokens",
    "/defi": "/#defi",
}

CRAWL_PAGES = (
    "/", "/pricing", "/store", "/venom", "/venom/pilot", "/venom/review", "/sitemap",
    "/refunds", "/seal", "/seal/check", "/marketplace", "/shield",
    "/blog", "/blog/memory-protection", "/store/parahelion",
    "/store/venom-security-review", "/products", "/toa", "/live",
)

# Machine endpoints and authenticated surfaces are not page links for
# this purpose: /api/a2a/quote answers 400 without parameters by
# design, and /api/* + /.well-known/* are not HTML pages.
_SKIP_PREFIXES = ("/api/", "/.well-known/", "/static/", "/v1/")


@pytest.fixture(scope="module")
def app():
    from sincor2.mvp_app import app as flask_app

    flask_app.config.update(TESTING=True)
    return flask_app


@pytest.fixture(scope="module")
def client(app):
    return app.test_client()


def test_section_paths_redirect_to_homepage_anchors(client):
    for path, location in SECTION_REDIRECTS.items():
        resp = client.get(path)
        assert resp.status_code in (301, 302), f"{path} -> {resp.status_code}"
        assert resp.headers["Location"] == location


def test_homepage_anchors_exist(client):
    html = client.get("/").get_data(as_text=True)
    for anchor in ('id="platform"', 'id="tokens"', 'id="defi"'):
        assert anchor in html


def _internal_paths(html: str):
    paths = set()
    for href in re.findall(r'href="([^"]+)"', html):
        if href.startswith("/") and not href.startswith("//"):
            path = urlparse(href).path or "/"
            if not path.startswith(_SKIP_PREFIXES):
                paths.add(path)
    return paths


def test_no_dead_internal_links_on_public_pages(client):
    targets = set()
    for page in CRAWL_PAGES:
        resp = client.get(page)
        assert resp.status_code == 200, f"crawl page {page} -> {resp.status_code}"
        targets |= _internal_paths(resp.get_data(as_text=True))
    assert targets, "crawl found no internal links"
    dead = []
    for path in sorted(targets):
        code = client.get(path).status_code
        if code == 404:
            dead.append(path)
    assert dead == [], f"internal links that 404: {dead}"


def test_refunds_page_states_terms_section_8(client):
    resp = client.get("/refunds")
    assert resp.status_code == 200
    html = resp.get_data(as_text=True)
    # The Terms section 8 policy, verbatim substance.
    assert "within 14 days of purchase" in html
    assert "refundable at SINCOR's reasonable discretion" in html
    assert "court@getsincor.com" in html
    assert "order ID" in html
    assert "We process eligible refunds within 5–10 business days" in html
    assert "refunded on-chain to the wallet that paid" in html


def test_refunds_page_has_no_invented_terms(client):
    html = client.get("/refunds").get_data(as_text=True)
    # Terms that appeared on the pre-fix page but exist nowhere in the
    # Terms of Service: they were new commitments and are removed.
    for invented in (
        "unused portion",
        "full refund",
        "7 days",
        "2 business days",
        "Chargebacks",
        "money-back",
    ):
        assert invented not in html, f"/refunds still promises: {invented}"


def test_refunds_linked_from_shared_footer(client):
    for page in ("/", "/pricing", "/store", "/venom"):
        html = client.get(page).get_data(as_text=True)
        assert 'href="/refunds"' in html, f"{page} footer lacks the refunds link"


def _sitemap_paths(client):
    body = client.get("/sitemap.xml").get_data(as_text=True)
    return [urlparse(loc).path or "/" for loc in re.findall(r"<loc>([^<]+)</loc>", body)]


def test_sitemap_xml_lists_real_public_pages(client):
    paths = _sitemap_paths(client)
    assert len(paths) >= 70, f"sitemap lists only {len(paths)} URLs"
    for expected in (
        "/", "/refunds", "/venom/pilot", "/marketplace", "/products/intel",
        "/products/report", "/earn", "/buy", "/scan", "/guides",
        "/store/parahelion", "/blog/memory-protection",
    ):
        assert expected in paths, f"sitemap is missing {expected}"


def test_sitemap_xml_excludes_non_public_pages(client):
    paths = _sitemap_paths(client)
    # /dashboard redirects to /login; it is not a public page.
    assert "/dashboard" not in paths


def test_every_sitemap_entry_returns_200(client):
    paths = _sitemap_paths(client)
    not_ok = {}
    for path in paths:
        code = client.get(path).status_code
        if code != 200:
            not_ok[path] = code
    assert not_ok == {}, f"sitemap entries that do not return 200: {not_ok}"


def test_sitemap_page_drops_non_public_rows(client):
    html = client.get("/sitemap").get_data(as_text=True)
    assert 'href="/admin/training-vault"' not in html
    assert 'href="/dashboard"' not in html
    assert 'href="/refunds"' in html

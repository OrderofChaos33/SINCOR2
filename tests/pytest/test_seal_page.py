"""SEAL page tests (founder-ordered build, 2026-12-10).

/seal serves the SEAL (Sealed Envelope Authorization Layer) product
page (templates/seal.html), mirroring the /venom page's layout: hero
brand film, design facts, the mechanism, the signed record spelled
out, properties, controls, the Break the SEAL challenge teaser,
an honesty box, and store/marketplace CTAs.

Unlike /venom (whose film is inlined as base64 parts), the SEAL hero
film is served as a real static file. Claims discipline is pinned by
test: the page must never claim revocation (the v1 record has no
revocation store), never claim replay-proof transfer records (the v2
transfer verifier carries an open finding), never use superlatives,
never name a signature scheme for the v1 record, never price SEAL,
and must present Break the SEAL as opening January 7, 2027, not live.
"""
from __future__ import annotations

import os
import re

import pytest


@pytest.fixture(scope="module")
def client():
    from sincor2.mvp_app import app

    app.config.update(TESTING=True)
    return app.test_client()


@pytest.fixture(scope="module")
def seal_html(client):
    resp = client.get("/seal")
    assert resp.status_code == 200
    return resp.get_data(as_text=True)


def test_seal_page_serves(client):
    resp = client.get("/seal")
    assert resp.status_code == 200
    assert "SEAL" in resp.get_data(as_text=True)


def test_seal_hero_video_is_a_served_static_file(seal_html):
    assert "<video" in seal_html
    assert 'src="/static/seal_hero.mp4"' in seal_html
    assert 'poster="/static/seal_hero_poster.jpg"' in seal_html
    # The base64 inlining mistake from /venom must not be repeated.
    assert "data:application/octet-stream;base64" not in seal_html
    assert "data:video" not in seal_html


def test_seal_hero_media_exists_and_is_web_sized(client):
    from sincor2.mvp_app import app

    hero = os.path.join(app.static_folder, "seal_hero.mp4")
    assert os.path.isfile(hero), hero
    size = os.path.getsize(hero)
    assert 0 < size < 9_000_000, size  # web-optimized, VENOM-class weight
    poster = os.path.join(app.static_folder, "seal_hero_poster.jpg")
    assert os.path.isfile(poster), poster
    resp = client.get("/static/seal_hero.mp4")
    assert resp.status_code == 200


def test_seal_identity_medallion_and_fonts(seal_html):
    # SEAL's mark is the gold medallion (VENOM has the spider).
    assert 'id="seal-medallion"' in seal_html
    assert '<use href="#seal-medallion"/>' in seal_html
    # SEAL type system (decided 2026-12-04): Orbitron heads, Manrope body.
    assert "Orbitron" in seal_html
    assert "Manrope" in seal_html


def test_seal_definition_and_mechanism(seal_html):
    flat = re.sub(r"\s+", " ", seal_html)  # copy wraps across source lines
    assert "Sealed Envelope Authorization Layer" in flat
    assert "deterministic spend envelopes and intent locking" in flat
    assert "no valid record, no payment" in flat
    for step in ("The Envelope", "The Window", "The Check", "The Hold"):
        assert step in flat, step


def test_seal_record_fields_spelled_out(seal_html):
    assert "Thirteen fields" in seal_html
    for label in (
        "Capability",
        "Chain IDs",
        "Token allowlist, in",
        "Token allowlist, out",
        "Treasury",
        "Max spend per run",
        "Slippage bound",
        "Not-before",
        "Expiry",
        "Nonce",
        "Approvers",
        "Quorum",
        "Receipt owner",
    ):
        assert label in seal_html, label


def test_seal_ctas_are_store_and_marketplace(seal_html):
    assert 'href="/marketplace"' in seal_html
    assert 'href="/store"' in seal_html
    # No invented SEAL price and no checkout: SEAL is not sold on this page.
    assert "paypal.com" not in seal_html
    assert "$" not in seal_html


def test_seal_challenge_is_teased_not_live(seal_html):
    assert "BREAK THE" in seal_html
    assert "January 7, 2027" in seal_html
    assert "not open yet" in seal_html
    assert "takes no entries" in seal_html


def test_seal_claims_scan(seal_html):
    low = seal_html.lower()
    # No revocation claim: the v1 record has no revocation store.
    assert "revok" not in low
    # No replay-proof claim: the v2 transfer verifier has an open finding.
    assert "replay-proof" not in low
    assert "replay proof" not in low
    # No superlatives, no "safest software" framing.
    assert "safest" not in low
    # The v1 record's signature scheme is never named on the page.
    assert "eip-712" not in low
    assert "eip-191" not in low
    assert "eip712" not in low
    assert "eip191" not in low
    # Copy rules: no em dashes, no deployed-contract implication.
    assert "—" not in seal_html
    assert "contracts are not deployed" in seal_html


def test_seal_in_sitemap_xml(client):
    resp = client.get("/sitemap.xml")
    assert resp.status_code == 200
    assert "/seal" in resp.get_data(as_text=True)


def test_seal_linked_from_existing_pages(client):
    # /venom is an orphan with zero internal links; /seal must not be.
    home = client.get("/?inner=1")
    assert home.status_code == 200
    assert 'href="/seal"' in home.get_data(as_text=True)
    sitemap = client.get("/sitemap")
    assert sitemap.status_code == 200
    assert 'href="/seal"' in sitemap.get_data(as_text=True)

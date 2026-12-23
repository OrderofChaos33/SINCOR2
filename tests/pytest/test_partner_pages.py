"""Private partner pages (share-by-link, token-gated, noindex)."""
from __future__ import annotations

import pytest

TOKEN = "test-partner-token-0123456789abcdef"


@pytest.fixture(scope="module")
def app():
    from sincor2.mvp_app import app as flask_app

    flask_app.config.update(TESTING=True)
    return flask_app


@pytest.fixture()
def client(app):
    return app.test_client()


def test_partner_page_unset_token_is_404(client, monkeypatch):
    monkeypatch.delenv("BIQ_PARTNER_TOKEN", raising=False)
    assert client.get("/partner/anything").status_code == 404


def test_partner_page_wrong_token_is_404(client, monkeypatch):
    monkeypatch.setenv("BIQ_PARTNER_TOKEN", TOKEN)
    assert client.get("/partner/wrong-token").status_code == 404
    assert client.get("/partner").status_code == 404


def test_partner_page_short_token_refused(client, monkeypatch):
    monkeypatch.setenv("BIQ_PARTNER_TOKEN", "short")
    assert client.get("/partner/short").status_code == 404


def test_partner_page_renders_for_blockchainiq(client, monkeypatch):
    monkeypatch.setenv("BIQ_PARTNER_TOKEN", TOKEN)
    resp = client.get(f"/partner/{TOKEN}")
    assert resp.status_code == 200
    assert resp.headers["X-Robots-Tag"].startswith("noindex")
    assert "no-store" in resp.headers["Cache-Control"]
    assert "no-referrer" in resp.headers["Referrer-Policy"]
    html = resp.get_data(as_text=True)
    assert "Blockchain IQ" in html
    assert "SINCOR proves who authorized each payment" in html
    assert "/venom/review" in html
    # Private: the page must never carry the review or the recording.
    assert "collateral-check review, its recording" in html  # privacy line only


def test_partner_page_not_in_sitemap(client):
    xml = client.get("/sitemap.xml").get_data(as_text=True)
    assert "<loc>http://localhost/partner" not in xml

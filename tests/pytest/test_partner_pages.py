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
    # Exact-URL match: the public /partners program page was added to
    # the sitemap on 2026-12-25 (SEO scope decision) and its <loc>
    # contains "/partner" as a prefix substring. What must never be
    # listed is this private page's own URL, bare or tokenised.
    assert "<loc>http://localhost/partner</loc>" not in xml
    assert "<loc>http://localhost/partner/" not in xml


def test_demo_record_requires_token(client, monkeypatch):
    monkeypatch.setenv("BIQ_PARTNER_TOKEN", TOKEN)
    assert client.get("/partner/nope/record").status_code == 404
    assert client.post("/partner/nope/verify", json={}).status_code == 404
    assert client.get("/partner/nope/one-pager").status_code == 404


def test_demo_record_signs_and_verifies(client, monkeypatch):
    monkeypatch.setenv("BIQ_PARTNER_TOKEN", TOKEN)
    rec = client.get(f"/partner/{TOKEN}/record").get_json()
    assert rec["envelope"]["alg"] == "Ed25519+ML-DSA-65"
    assert rec["payload"]["provider"] == "Blockchain IQ"
    assert rec["verification"]["ok"] is True
    ok = client.post(f"/partner/{TOKEN}/verify", json=rec).get_json()
    assert ok["ok"] is True and ok["ed25519"] and ok["mldsa"]
    rec["payload"]["amount_atomic"] = 1
    bad = client.post(f"/partner/{TOKEN}/verify", json=rec).get_json()
    assert bad["ok"] is False


def test_demo_verify_rejects_non_json(client, monkeypatch):
    monkeypatch.setenv("BIQ_PARTNER_TOKEN", TOKEN)
    resp = client.post(f"/partner/{TOKEN}/verify", data="nope",
                       content_type="text/plain")
    assert resp.status_code == 400


def test_one_pager_served_with_token(client, monkeypatch):
    monkeypatch.setenv("BIQ_PARTNER_TOKEN", TOKEN)
    resp = client.get(f"/partner/{TOKEN}/one-pager")
    assert resp.status_code == 200
    assert resp.mimetype == "application/pdf"
    assert resp.data[:4] == b"%PDF"


def test_page_has_demo_and_copy_sections(client, monkeypatch):
    monkeypatch.setenv("BIQ_PARTNER_TOKEN", TOKEN)
    html = client.get(f"/partner/{TOKEN}").get_data(as_text=True)
    for needle in ("Try a signed record", "pd-verify", "/static/partner_demo.js",
                   "Copy for your site", "one-pager", "Verified calls"):
        assert needle in html

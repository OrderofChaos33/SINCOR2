"""SINCOR storefront: /store index, product pages, config-gated buy
buttons, and the token-gated delivery route.

The store sells three packaged digital products from getsincor.com
itself. Buy buttons are gated on per-product PayPal payment links held
in env config (SINCOR_STORE_PAYPAL_*); while a link is unset the button
must render an honest disabled "Opening soon" state — never a dead
link. Deliverables are served only through /store/download/<slug> with
an unguessable, single-product, expiring token, from the private
directory named by SINCOR_STORE_DELIVERY_DIR. Deliverable files are
never in the repo; tests use a temp delivery dir.
"""
from __future__ import annotations

import os

import pytest

PAYPAL_ENVS = (
    "SINCOR_STORE_PAYPAL_AI_GOVERNANCE_SUITE",
    "SINCOR_STORE_PAYPAL_COMPLIANCE_ROADMAP",
    "SINCOR_STORE_PAYPAL_GROWTH_FORECAST",
)

PRODUCTS = (
    ("ai-governance-template-suite", "AI Governance Template Suite", "$79"),
    ("compliance-roadmap", "Compliance Roadmap", "$49"),
    ("growth-forecast-template", "Growth Forecast Template", "$27"),
)


@pytest.fixture
def client(monkeypatch):
    os.environ.setdefault("FLASK_ENV", "test")
    os.environ.setdefault("ENVIRONMENT", "test")
    os.environ.setdefault("SECRET_KEY", "test-secret-key-32-char-minimum-ok!")
    os.environ.setdefault("JWT_SECRET_KEY", "test-jwt-secret-key-32-char-minimum-ok")
    os.environ.setdefault("ADMIN_USERNAME", "admin")
    os.environ.setdefault("ADMIN_PASSWORD", "admin-password-32-char-minimum-ok")
    for env in PAYPAL_ENVS:
        monkeypatch.delenv(env, raising=False)
    monkeypatch.delenv("SINCOR_STORE_DELIVERY_DIR", raising=False)
    from sincor2.mvp_app import app

    app.config["TESTING"] = True
    return app.test_client()


# ---------------- store index + product pages ----------------


def test_store_index_renders_all_products_with_prices(client):
    resp = client.get("/store")
    assert resp.status_code == 200
    body = resp.get_data(as_text=True)
    for slug, name, price in PRODUCTS:
        assert name in body
        assert price in body
        assert f"/store/{slug}" in body


def test_product_pages_render(client):
    for slug, name, price in PRODUCTS:
        resp = client.get(f"/store/{slug}")
        assert resp.status_code == 200, slug
        body = resp.get_data(as_text=True)
        assert name in body
        assert price in body


def test_unknown_product_is_404(client):
    assert client.get("/store/no-such-product").status_code == 404


# ---------------- buy button gating ----------------


def test_buy_button_opening_soon_when_no_payment_link(client):
    for slug, _name, _price in PRODUCTS:
        resp = client.get(f"/store/{slug}")
        body = resp.get_data(as_text=True)
        assert "Opening soon" in body
        assert "disabled" in body
        assert "paypal.com" not in body.lower()


def test_store_index_also_shows_opening_soon_state(client):
    body = client.get("/store").get_data(as_text=True)
    assert "Opening soon" in body
    assert "paypal.com" not in body.lower()


def test_buy_button_links_to_paypal_when_configured(client, monkeypatch):
    link = "https://www.paypal.com/ncp/payment/TESTLINK123"
    monkeypatch.setenv("SINCOR_STORE_PAYPAL_COMPLIANCE_ROADMAP", link)
    body = client.get("/store/compliance-roadmap").get_data(as_text=True)
    assert link in body
    assert "Opening soon" not in body
    # The other products stay gated off.
    other = client.get("/store/growth-forecast-template").get_data(as_text=True)
    assert "Opening soon" in other


# ---------------- token-gated download ----------------


@pytest.fixture
def delivery_dir(tmp_path, monkeypatch):
    files = {
        "ai-governance-template-suite": ("AI-Governance-Template-Suite.zip", b"ZIP-BYTES"),
        "compliance-roadmap": ("Small-Company-Compliance-Roadmap.pdf", b"PDF-ROADMAP"),
        "growth-forecast-template": ("90-Day-Growth-Forecast-Template.pdf", b"PDF-FORECAST"),
    }
    for _slug, (fname, payload) in files.items():
        (tmp_path / fname).write_bytes(payload)
    monkeypatch.setenv("SINCOR_STORE_DELIVERY_DIR", str(tmp_path))
    return files


def _mint(slug, ttl_seconds=3600):
    from sincor2.storefront import mint_download_token
    from sincor2.mvp_app import app

    return mint_download_token(
        slug, secret=app.config["SECRET_KEY"], ttl_seconds=ttl_seconds
    )


def test_download_without_token_is_refused(client, delivery_dir):
    resp = client.get("/store/download/compliance-roadmap")
    assert resp.status_code == 403


def test_download_with_garbage_token_is_refused(client, delivery_dir):
    resp = client.get("/store/download/compliance-roadmap?token=not-a-token")
    assert resp.status_code == 403


def test_download_with_tampered_token_is_refused(client, delivery_dir):
    token = _mint("compliance-roadmap")
    tampered = token[:-2] + ("aa" if not token.endswith("aa") else "bb")
    resp = client.get(f"/store/download/compliance-roadmap?token={tampered}")
    assert resp.status_code == 403


def test_download_with_expired_token_is_refused(client, delivery_dir):
    token = _mint("compliance-roadmap", ttl_seconds=-10)
    resp = client.get(f"/store/download/compliance-roadmap?token={token}")
    assert resp.status_code == 403


def test_download_token_is_single_product(client, delivery_dir):
    token = _mint("ai-governance-template-suite")
    resp = client.get(f"/store/download/compliance-roadmap?token={token}")
    assert resp.status_code == 403


def test_download_with_valid_token_serves_the_right_file(client, delivery_dir):
    token = _mint("compliance-roadmap")
    resp = client.get(f"/store/download/compliance-roadmap?token={token}")
    assert resp.status_code == 200
    assert resp.data == b"PDF-ROADMAP"
    assert "attachment" in resp.headers.get("Content-Disposition", "")


def test_download_unknown_product_is_404(client, delivery_dir):
    token = _mint("compliance-roadmap")
    resp = client.get(f"/store/download/no-such-product?token={token}")
    assert resp.status_code == 404


def test_download_without_delivery_dir_is_404(client, monkeypatch):
    monkeypatch.delenv("SINCOR_STORE_DELIVERY_DIR", raising=False)
    token = _mint("compliance-roadmap")
    resp = client.get(f"/store/download/compliance-roadmap?token={token}")
    assert resp.status_code == 404


# ---------------- admin token minting ----------------


def test_admin_mint_requires_admin_key(client):
    resp = client.post("/store/admin/token", json={"product": "compliance-roadmap"})
    assert resp.status_code in (401, 403)


def test_admin_mint_issues_working_token(client, delivery_dir):
    resp = client.post(
        "/store/admin/token",
        json={"product": "growth-forecast-template"},
        headers={"X-Admin-Key": os.environ["ADMIN_PASSWORD"]},
    )
    assert resp.status_code == 200
    token = resp.get_json()["token"]
    dl = client.get(f"/store/download/growth-forecast-template?token={token}")
    assert dl.status_code == 200
    assert dl.data == b"PDF-FORECAST"


def test_admin_mint_rejects_unknown_product(client):
    resp = client.post(
        "/store/admin/token",
        json={"product": "nope"},
        headers={"X-Admin-Key": os.environ["ADMIN_PASSWORD"]},
    )
    assert resp.status_code == 400

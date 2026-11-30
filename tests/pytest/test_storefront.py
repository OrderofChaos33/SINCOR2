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

Expansion (2026-11-29): the full sellable SKU catalog is paged too —
each SKU with its recorded PayPal link / plan URL as the default
checkout (env-overridable per option), the six over-$100K engagements
on a "Request invoice" route instead of any payment link, badges
limited to truthful marks, and an upsell ("appropriate next step")
block per page. Trap SKUs P13/P48/P52, the non-product P17, and the
un-offered P41 must never appear.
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


# ---------------- expansion: full SKU catalog ----------------

from sincor2 import storefront as _storefront

EXCLUDED_SKUS = {"P13", "P48", "P52", "P17", "P41"}

# Instruments belonging to excluded SKUs — must never render anywhere.
TRAP_INSTRUMENTS = (
    "NT6EHHDK4J7KW",  # P13 fixed-price link
    "HGP4XKGC29S9L",  # P48 fixed-price link
    "P-4AM53136VY6659338NL6UPKY",  # P48 plan
    "P-1L051040C0363940VNL6UTII",  # P52 plan
)

INVOICE_SLUGS = (
    "yield-aggregator-vault",
    "intent-solver-dark-pool",
    "lending-optimizer",
    "options-protocol",
    "credit-underwriting",
    "self-improving-defi-os",
)


def test_catalog_has_no_excluded_skus():
    skus = {p.get("sku") for p in _storefront.ALL_PRODUCTS}
    assert not (skus & EXCLUDED_SKUS)
    # 3 template products + 30 SKU products.
    assert len(_storefront.ALL_PRODUCTS) == 33
    assert len(_storefront.SKU_PRODUCTS) == 30


def test_every_product_page_renders_with_its_price(client):
    import html as _html

    for product in _storefront.ALL_PRODUCTS:
        resp = client.get(f"/store/{product['slug']}")
        assert resp.status_code == 200, product["slug"]
        body = resp.get_data(as_text=True)
        assert _html.escape(product["name"]) in body
        expected = product.get("price_display") or f"${product['price_usd']}"
        assert expected in body, product["slug"]


def test_no_trap_instruments_on_any_page(client):
    slugs = [p["slug"] for p in _storefront.ALL_PRODUCTS] + [""]
    for slug in slugs:
        body = client.get(f"/store/{slug}" if slug else "/store").get_data(as_text=True)
        for instrument in TRAP_INSTRUMENTS:
            assert instrument not in body, (slug, instrument)


def test_index_groups_cover_the_whole_catalog(client):
    body = client.get("/store").get_data(as_text=True)
    for category in (
        "Playbooks &amp; templates",
        "Security reviews",
        "Marketplace &amp; protocol",
        "DeFi suite engagements",
        "Intelligence &amp; fleets",
    ):
        assert category in body
    for product in _storefront.ALL_PRODUCTS:
        assert f"/store/{product['slug']}" in body


def test_link_product_checkout_uses_recorded_paypal_link(client):
    body = client.get("/store/bridge-optimizer").get_data(as_text=True)
    assert "https://www.paypal.com/ncp/payment/U9C85URYHHR4L" in body
    assert "Opening soon" not in body


def test_checkout_link_env_override_wins_over_recorded_link(client, monkeypatch):
    override = "https://www.paypal.com/ncp/payment/OVERRIDE27"
    monkeypatch.setenv("SINCOR_STORE_PAYPAL_P27", override)
    body = client.get("/store/bridge-optimizer").get_data(as_text=True)
    assert override in body
    assert "U9C85URYHHR4L" not in body


def test_invoice_products_have_no_paypal_route(client):
    for slug in INVOICE_SLUGS:
        body = client.get(f"/store/{slug}").get_data(as_text=True)
        assert "Request invoice" in body, slug
        assert "mailto:court@getsincor.com" in body, slug
        assert "paypal.com" not in body.lower(), slug


def test_plan_product_renders_all_tier_subscribe_urls(client):
    body = client.get("/store/agent-fleet-subscriptions").get_data(as_text=True)
    for plan in (
        "P-9NK58143K8388673GNL6UP5Y",
        "P-78E73556V7551753YNL6UQTI",
        "P-57H68938CJ153673PNL6URII",
    ):
        assert plan in body


def test_venom_page_carries_full_ladder_and_roving_plans(client):
    body = client.get("/store/venom-security-review").get_data(as_text=True)
    assert "MABLHBCRCRWWS" in body  # Flagship BITE link
    assert "R9PDKK8FJJ65W" in body  # Indie BITE link
    for plan in (
        "P-03U19506VV3585142NMAW3HA",
        "P-9HC01350EL644452DNMAW36A",
        "P-4EG74993N9052081ENMAW4RQ",
    ):
        assert plan in body
    # The upsell on this page is the BITE -> ANTIVENOM step.
    assert "ANTIVENOM Roving" in body
    assert "#checkout" in body


def test_every_page_has_an_upsell_block_linking_onward(client):
    for product in _storefront.ALL_PRODUCTS:
        body = client.get(f"/store/{product['slug']}").get_data(as_text=True)
        assert "The appropriate next step" in body, product["slug"]


def test_upsell_targets_are_real_product_pages(client):
    body = client.get("/store/compliance-roadmap").get_data(as_text=True)
    assert 'href="/store/ai-governance-template-suite"' in body
    body = client.get("/store/bridge-optimizer").get_data(as_text=True)
    assert 'href="/store/venom-security-review"' in body


def test_badges_are_truthful_only(client):
    assert set(_storefront.BADGES) == {"direct", "bbb", "paypal", "base", "invoice"}
    body = client.get("/store/bridge-optimizer").get_data(as_text=True)
    assert "BBB profile" in body
    assert "not an accreditation" in body
    # No certification badge may be claimed — none has been earned.
    for bogus in ("SOC 2 certified", "ISO certified", "BBB Accredited"):
        assert bogus not in body


def test_sku_download_route_is_404(client, delivery_dir):
    token = _mint("compliance-roadmap")
    resp = client.get(f"/store/download/bridge-optimizer?token={token}")
    assert resp.status_code == 404

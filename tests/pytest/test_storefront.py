"""SINCOR storefront: /store index, product pages, config-gated buy
buttons, and the token-gated delivery route.

The store's three packaged digital products ($79/$49/$27) sit under
the $3,500 public-listing floor (founder directive 2026-12-03): they
are unlisted, not deleted — no index card, product pages 404 — while
their records, per-product env-gated checkout options
(SINCOR_STORE_PAYPAL_*), and the token-gated delivery route stay fully
wired for private sales. Deliverables are served only through
/store/download/<slug> with an unguessable, single-product, expiring
token, from the private directory named by
SINCOR_STORE_DELIVERY_DIR. Deliverable files are never in the repo;
tests use a temp delivery dir.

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


def test_template_products_unlisted_but_records_intact(client):
    # Under the $3,500 floor: no public page, no index card — but the
    # record survives so private offers and downloads keep working.
    index = client.get("/store").get_data(as_text=True)
    for slug, name, _price in PRODUCTS:
        assert client.get(f"/store/{slug}").status_code == 404, slug
        assert f"/store/{slug}" not in index, slug
        assert name not in index, slug
        record = _storefront.get_product(slug)
        assert record is not None, slug
        assert record.get("listed") is False, slug


def test_unknown_product_is_404(client):
    assert client.get("/store/no-such-product").status_code == 404


# ---------------- buy button gating ----------------


def test_template_checkout_gate_still_resolves_via_env(client, monkeypatch):
    # Unlisted is not deleted: the per-product env gate on the template
    # products' checkout options keeps working for private sales.
    record = _storefront.get_product("compliance-roadmap")
    (opt,) = _storefront.checkout_options(record)
    assert opt["kind"] == "paypal"
    assert opt["enabled"] is False  # no recorded link, env unset
    assert opt["url"] == ""
    link = "https://www.paypal.com/ncp/payment/TESTLINK123"
    monkeypatch.setenv("SINCOR_STORE_PAYPAL_COMPLIANCE_ROADMAP", link)
    (opt,) = _storefront.checkout_options(record)
    assert opt["enabled"] is True
    assert opt["url"] == link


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
    # 3 template products + 34 SKU products (PARAHELION added 2026-12-03;
    # the three AntiVenom Extension records added 2026-12-17).
    # Nothing is ever deleted for the listing floor — records move
    # between ALL_PRODUCTS and LISTED_PRODUCTS only.
    assert len(_storefront.ALL_PRODUCTS) == 37
    assert len(_storefront.SKU_PRODUCTS) == 34


def test_every_product_page_renders_with_its_price(client):
    import html as _html

    for product in _storefront.LISTED_PRODUCTS:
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
    # Only categories with at least one listed product render; the
    # playbook and marketplace categories are entirely under the floor.
    for category in (
        "Security reviews",
        "DeFi suite engagements",
        "Intelligence &amp; fleets",
    ):
        assert category in body
    for category in ("Playbooks &amp; templates", "Marketplace &amp; protocol"):
        assert category not in body
    for product in _storefront.LISTED_PRODUCTS:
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


def test_fleet_subscriptions_unlisted_but_plans_intact(client):
    # All three tiers are under the $3,500/mo floor: no public page,
    # but the record and its plan URLs stay resolvable for private
    # offers already made.
    assert client.get("/store/agent-fleet-subscriptions").status_code == 404
    record = _storefront.get_product("agent-fleet-subscriptions")
    assert record is not None
    assert record.get("listed") is False
    urls = [o["url"] for o in _storefront.checkout_options(record) if o["enabled"]]
    for plan in (
        "P-9NK58143K8388673GNL6UP5Y",
        "P-78E73556V7551753YNL6UQTI",
        "P-57H68938CJ153673PNL6URII",
    ):
        assert any(plan in url for url in urls), plan


# ---------------- Listing floor + Parahelion (founder directive 2026-12-03) ----------------
# Corrected spec: PARAHELION is the inquiry-only flagship; the VENOM
# Pilot ($3,500) and Flagship BITE ($9,500) are listed and buyable;
# EVERYTHING under $3,500 — products and checkout options alike — is
# unlisted, never deleted, so private offers keep working links.

VENOM_RESTORED_INSTRUMENTS = (
    "KDEQPUQKQH46W",  # Pilot $3,500 link — renders again
    "MABLHBCRCRWWS",  # Flagship BITE $9,500 link — renders again
)

VENOM_HIDDEN_INSTRUMENTS = (
    "R9PDKK8FJJ65W",  # Indie BITE link — recorded, never rendered
    "P-03U19506VV3585142NMAW3HA",  # ANTIVENOM Sentinel plan
    "P-9HC01350EL644452DNMAW36A",  # ANTIVENOM Warden plan
    "P-4EG74993N9052081ENMAW4RQ",  # ANTIVENOM Apex plan
)

VENOM_ALL_INSTRUMENTS = VENOM_RESTORED_INSTRUMENTS + VENOM_HIDDEN_INSTRUMENTS

REMOVED_TIER_STRINGS = (
    "Indie Review",
    "Indie BITE",
)

# Checkout-consistency fix 2026-12-07 (§4a): ANTIVENOM Roving is no
# longer a removed/hidden tier in copy — /venom publicly names it as
# the monthly patrol (Sentinel $497 / Warden $1,497 / Apex $2,997).
# Its PayPal plan IDs (VENOM_HIDDEN_INSTRUMENTS above) still never
# render: the options stay unlisted in the catalog record.
ROVING_PUBLIC_STRINGS = (
    "ANTIVENOM Roving",
    "Sentinel at $497",
    "Warden at $1,497",
    "Apex at $2,997",
)

# Every product priced under the $3,500 floor (monthly price for
# subscriptions): unlisted, page 404, absent from the index.
UNLISTED_UNDER_FLOOR = (
    "ai-governance-template-suite",  # $79 one-time
    "compliance-roadmap",  # $49 one-time
    "growth-forecast-template",  # $27 one-time
    "audit-express",  # $500 one-time
    "kya-verification",  # $1.35 per verification
    "sinax-licensing",  # $1,149 per seat per year
    "ifd-intelligence",  # $49 report / $149/mo plan
    "agent-fleet-subscriptions",  # $297/$997/$2,997 per month
    "antivenom-extension-solo-pro",  # $60/yr or $6/mo per device
    "antivenom-extension-team-pro",  # $96/yr or $10/mo per device
    "antivenom-extension-enterprise",  # $499/mo base band, agreement sale
)


def test_venom_review_listed_and_buyable_with_hidden_tiers_intact(client):
    resp = client.get("/store/venom-security-review")
    assert resp.status_code == 200
    body = resp.get_data(as_text=True)
    # Pilot + Flagship present and buyable, checkout links rendering.
    assert "$3,500" in body
    assert "$9,500" in body
    for instrument in VENOM_RESTORED_INSTRUMENTS:
        assert instrument in body, instrument
    # The sub-floor options never render on the page.
    for instrument in VENOM_HIDDEN_INSTRUMENTS:
        assert instrument not in body, instrument
    for text in REMOVED_TIER_STRINGS:
        assert text not in body, text
    index = client.get("/store").get_data(as_text=True)
    assert "/store/venom-security-review" in index
    # The record keeps ALL six instruments resolvable — the hidden ones
    # included — so offers already made privately keep working links.
    record = _storefront.get_product("venom-security-review")
    assert record is not None
    assert record.get("listed", True) is True
    urls = [o["url"] for o in _storefront.checkout_options(record) if o["enabled"]]
    for instrument in VENOM_ALL_INSTRUMENTS:
        assert any(instrument in url for url in urls), instrument
    hidden = [o for o in record["checkout"] if o.get("listed") is False]
    assert len(hidden) == 4  # Indie + Sentinel + Warden + Apex options


def test_removed_tiers_absent_from_rendered_security_pages(client):
    for path in ("/store", "/store/parahelion", "/venom"):
        body = client.get(path).get_data(as_text=True)
        for instrument in VENOM_HIDDEN_INSTRUMENTS:
            assert instrument not in body, (path, instrument)
        for text in REMOVED_TIER_STRINGS:
            assert text not in body, (path, text)


def test_venom_page_publicly_names_roving_tiers(client):
    # New canon (§4a, 2026-12-07): /venom names ANTIVENOM Roving as the
    # monthly patrol with its three priced tiers, and the old false
    # denial ("not sold separately or by the month") is gone.
    body = client.get("/venom").get_data(as_text=True)
    for text in ROVING_PUBLIC_STRINGS:
        assert text in body, text
    assert "not sold separately or by the month" not in body


def test_nothing_listed_under_3500(client):
    # 37 records in the data; exactly the 11 sub-floor products unlisted.
    assert len(_storefront.ALL_PRODUCTS) == 37
    assert len(_storefront.LISTED_PRODUCTS) == 26
    unlisted = {
        p["slug"] for p in _storefront.ALL_PRODUCTS if not p.get("listed", True)
    }
    assert unlisted == set(UNLISTED_UNDER_FLOOR)
    index = client.get("/store").get_data(as_text=True)
    for slug in UNLISTED_UNDER_FLOOR:
        assert client.get(f"/store/{slug}").status_code == 404, slug
        assert f"/store/{slug}" not in index, slug
        record = _storefront.get_product(slug)
        assert record is not None, slug  # unlisted, never deleted
    # Every listed product's headline price clears the floor
    # (PARAHELION's is hidden by design and checked separately).
    import re

    for product in _storefront.LISTED_PRODUCTS:
        if product.get("price_hidden"):
            continue
        display = product.get("price_display") or f"${product['price_usd']}"
        amount = float(re.search(r"\$([\d,]+)", display).group(1).replace(",", ""))
        assert amount >= 3500, (product["slug"], display)


def test_p51_platform_fee_option_unlisted_but_recorded(client):
    # P51 stays listed at $50,000 and its engagement link renders; the
    # $3,000/mo platform-fee subscribe option is under the floor, so it
    # is flagged unlisted on the option — never rendered, still
    # recorded and resolvable for engagements already made.
    resp = client.get("/store/vertical-swarms")
    assert resp.status_code == 200
    body = resp.get_data(as_text=True)
    assert "$50,000" in body
    assert "LEKXZUHRTEP5N" in body  # engagement checkout renders
    assert "P-2LT35607E84981926NL6UR3A" not in body  # platform plan does not
    assert "Subscribe — platform fee" not in body
    record = _storefront.get_product("vertical-swarms")
    assert record is not None
    assert record.get("listed", True) is True
    urls = [o["url"] for o in _storefront.checkout_options(record) if o["enabled"]]
    assert any("P-2LT35607E84981926NL6UR3A" in url for url in urls)
    hidden = [o for o in record["checkout"] if o.get("listed") is False]
    assert len(hidden) == 1  # the platform-fee option only


def test_parahelion_is_the_public_security_offering(client):
    resp = client.get("/store/parahelion")
    assert resp.status_code == 200
    body = resp.get_data(as_text=True)
    assert "PARAHELION" in body
    assert "SINCOR-certified actionable findings" in body
    assert "12 months" in body
    assert "24/7 ongoing security support" in body
    # The only call to action is the Ask-now meeting request.
    assert "Ask now" in body
    assert "mailto:court@getsincor.com?subject=Parahelion" in body
    assert "paypal.com" not in body.lower()
    index = client.get("/store").get_data(as_text=True)
    assert "/store/parahelion" in index
    assert "PARAHELION" in index


def test_parahelion_price_never_renders(client):
    for path in ("/store", "/store/parahelion", "/venom"):
        body = client.get(path).get_data(as_text=True)
        assert "33,000" not in body, path
        assert "33000" not in body, path
    # The price exists in the catalog data only — internal record.
    record = _storefront.get_product("parahelion")
    assert record["price_usd"] == 15000
    assert record["price_hidden"] is True


def test_every_page_has_an_upsell_block_linking_onward(client):
    for product in _storefront.LISTED_PRODUCTS:
        body = client.get(f"/store/{product['slug']}").get_data(as_text=True)
        assert "The appropriate next step" in body, product["slug"]


def test_upsell_targets_are_real_product_pages(client):
    body = client.get("/store/venom-security-review").get_data(as_text=True)
    assert 'href="/store/parahelion"' in body
    body = client.get("/store/bridge-optimizer").get_data(as_text=True)
    assert 'href="/store/parahelion"' in body


def test_badges_are_truthful_only(client):
    assert set(_storefront.BADGES) == {"direct", "bbb", "paypal", "base", "invoice"}
    body = client.get("/store/bridge-optimizer").get_data(as_text=True)
    assert "BBB profile" in body
    # Presentation doctrine (founder directive 2026-12-03): badges
    # render cleanly — the mark and the company name, no apology or
    # disclaimer prose beside them.
    assert "not an accreditation" not in body
    assert "a profile listing" not in body
    # No certification badge may be claimed — none has been earned.
    for bogus in ("SOC 2 certified", "ISO certified", "BBB Accredited", "Accredited"):
        assert bogus not in body


def test_sku_download_route_is_404(client, delivery_dir):
    token = _mint("compliance-roadmap")
    resp = client.get(f"/store/download/bridge-optimizer?token={token}")
    assert resp.status_code == 404


# ---- Tier contents redefined (founder directive 2026-12-03) ----
# Pilot = deep scan + certification + the complete technical manual
# + fix + completeness guarantee*. Flagship = Pilot + coverage on
# post-fix exploits* + ongoing protection*. PARAHELION = the max
# stack. Setup included on all plans ($5,000 value). The protective
# paper lives in the Terms, Section 19 (Security Engagements).


def test_venom_review_tier_contents_redefined(client):
    body = client.get("/store/venom-security-review").get_data(as_text=True)
    # Pilot: deep scan + certification + manual + fix + guarantee*.
    assert "deep scan + certification" in body
    assert "complete technical manual" in body
    assert "what it is, why it matters, how it would be exploited" in body
    assert "SINCOR certification" in body
    assert "The fix is included" in body
    assert "Completeness guarantee*" in body
    # Flagship: coverage* + ongoing protection* (twelve-month term
    # stated, per Terms 19.1), and the Pilot scope anchor renders.
    assert "Post-fix exploit coverage*" in body
    assert "Insurance on post-fix" not in body
    assert "Ongoing protection*" in body
    assert "for twelve months after the fix" in body
    assert "One bounded system: up to 1,500 lines of Solidity, or 1 core protocol module, fixed in writing before work begins" in body
    assert "scope call" not in body
    assert "within 30 days of Pilot delivery" in body
    # Setup included, and the quiet terms key renders on the page.
    assert "Setup included" in body
    assert "$5,000 value" in body
    assert "*See terms." in body


def test_parahelion_max_value_stack(client):
    body = client.get("/store/parahelion").get_data(as_text=True)
    assert "complete technical manual" in body
    assert "Completeness guarantee*" in body
    assert "Post-fix exploit coverage*" in body
    assert "fortress coverage" in body
    assert "No monthly limits and no additional costs*" in body
    assert "against the code submitted each quarter" in body
    assert "KYA agent identity and authorization" in body
    assert "SEAL settlement envelopes" in body
    assert "OFAC and compliance screening" in body
    assert "Quarterly deep re-scans" in body
    assert "Setup included" in body
    assert "$5,000 value" in body
    assert "*See terms." in body


def test_store_index_floor_note_scoped_to_what_is_for_sale(client):
    # Panel fix (2026-12-03): the floor note speaks to what is for
    # sale — the free scan card sits on the same screen and is not
    # for sale.
    body = client.get("/store").get_data(as_text=True)
    assert "Nothing for sale in this catalog is priced under $3,500" in body


def test_terms_security_engagements_section(client):
    resp = client.get("/terms")
    assert resp.status_code == 200
    body = resp.get_data(as_text=True)
    assert "19. Security Engagements" in body
    # The exact-steps condition and the exclusions are the protective
    # core — they live here, in the terms, not in the sales copy.
    assert "implements the prescribed Fix exactly as written in the Manual" in body
    assert "voids Coverage" in body
    assert "19.6 Exclusions" in body
    assert "not an insurance policy" in body
    assert "SINCOR is not a licensed insurer" in body

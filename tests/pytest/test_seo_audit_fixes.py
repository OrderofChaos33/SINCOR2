"""SEO audit fix tests (2026-12-25).

Covers the code-fixable findings of
~/workspace/org/reports/2026-12-25/SEO-AUDIT-getsincor.md:

- A1/A2 (as revised by the 2026-12-25 senior scope change): the
  sitemap gains /antivenom and /partners but deliberately does NOT
  list the 32 thin /products/<slug> stub pages (quality/cannibalization
  call); every URL it lists returns 200 on the production app.
- B1: /seal's og:image resolves (it pointed at a missing file).
- B2/B3/B5: OG/Twitter tags and canonicals on /products, the product
  detail pages, /antivenom, /pricing, /venom, /seal; og:image on
  /partners.
- B4: Product+Offer JSON-LD using only prices printed on the page
  (/pricing, /venom, /venom/pilot, /store/<slug>); FAQPage JSON-LD
  where the page already renders real Q&A (/pricing, /venom/pilot).
- C1/C2: /venom says "smart contract"; /marketplace says
  "agent marketplace" and "x402".
- A3: trailing-slash and /partner variants 301 to canonical URLs.
- llms.txt carries the plain-language SINCOR facts for AI search.
"""
from __future__ import annotations

import json
import re
from urllib.parse import urlparse

import pytest


@pytest.fixture(scope="module")
def app():
    from sincor2.mvp_app import app as flask_app

    flask_app.config.update(TESTING=True)
    return flask_app


@pytest.fixture(scope="module")
def client(app):
    return app.test_client()


def _html(client, path):
    resp = client.get(path)
    assert resp.status_code == 200, f"{path} -> {resp.status_code}"
    return resp.get_data(as_text=True)


def _json_ld(html):
    blocks = []
    for raw in re.findall(
        r'<script type="application/ld\+json">(.*?)</script>', html, re.S
    ):
        data = json.loads(raw)
        if isinstance(data, dict) and "@graph" in data:
            blocks.extend(data["@graph"])
        else:
            blocks.append(data)
    return blocks


def _of_type(blocks, type_name):
    return [b for b in blocks if isinstance(b, dict) and b.get("@type") == type_name]


# ---------------------------------------------------------------------------
# A1/A2 — sitemap completeness and truth
# ---------------------------------------------------------------------------


@pytest.fixture(scope="module")
def sitemap_paths(client):
    resp = client.get("/sitemap.xml")
    assert resp.status_code == 200
    locs = re.findall(r"<loc>([^<]+)</loc>", resp.get_data(as_text=True))
    return [urlparse(loc).path or "/" for loc in locs]


def test_sitemap_excludes_product_detail_pages(sitemap_paths):
    # Senior scope change 2026-12-25: the 32 product detail pages are
    # thin stubs and /store carries the overlapping catalog, so they
    # stay out of the sitemap on purpose. The /products index and the
    # legacy tier pages that were already listed stay listed.
    from sincor2.mvp_blueprints.pages import _PRODUCT_SLUGS

    assert len(_PRODUCT_SLUGS) == 32
    listed = [
        f"/products/{slug}"
        for slug in sorted(_PRODUCT_SLUGS)
        if f"/products/{slug}" in sitemap_paths
    ]
    assert listed == [], f"product detail pages must stay unlisted: {listed}"
    assert "/products" in sitemap_paths


def test_sitemap_lists_antivenom_and_partners(sitemap_paths):
    assert "/antivenom" in sitemap_paths
    assert "/partners" in sitemap_paths


def test_every_sitemap_url_returns_200(client, sitemap_paths):
    bad = [(p, client.get(p).status_code) for p in sitemap_paths]
    bad = [(p, code) for p, code in bad if code != 200]
    assert bad == [], f"sitemap URLs not returning 200: {bad}"


# ---------------------------------------------------------------------------
# B1 — /seal og:image resolves
# ---------------------------------------------------------------------------


def test_seal_og_image_resolves(client):
    html = _html(client, "/seal")
    match = re.search(r'property="og:image" content="([^"]+)"', html)
    assert match, "no og:image on /seal"
    path = urlparse(match.group(1)).path
    resp = client.get(path)
    assert resp.status_code == 200, f"og:image {path} -> {resp.status_code}"


# ---------------------------------------------------------------------------
# B2/B3/B5 — OG/Twitter tags and canonicals
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "path",
    [
        "/products",
        "/products/p01-yield-aggregator",
        "/pricing",
        "/venom",
        "/antivenom",
        "/seal",
    ],
)
def test_canonical_present(client, path):
    html = _html(client, path)
    # Templates serialize the tag as either ">" or "/>"; the fact under
    # test is a canonical link carrying the page's own URL.
    pattern = rf'<link rel="canonical" href="https://getsincor\.com{re.escape(path)}" ?/?>'
    assert re.search(pattern, html), f"missing canonical on {path}"


@pytest.mark.parametrize(
    "path",
    ["/products", "/products/p01-yield-aggregator", "/antivenom"],
)
def test_og_and_twitter_tags_present(client, path):
    html = _html(client, path)
    for needle in (
        'property="og:title"',
        'property="og:description"',
        'property="og:image"',
        'property="og:url"',
        'name="twitter:card"',
    ):
        assert needle in html, f"{needle} missing on {path}"


def test_partners_has_og_image_and_twitter_card(client):
    html = _html(client, "/partners")
    assert 'property="og:image"' in html
    assert 'name="twitter:card"' in html


# ---------------------------------------------------------------------------
# B4 — structured data from on-page facts only
# ---------------------------------------------------------------------------


def test_pricing_product_schema_uses_printed_price(client):
    html = _html(client, "/pricing")
    assert "$3,500" in html  # the price the page itself prints
    products = _of_type(_json_ld(html), "Product")
    assert products, "no Product schema on /pricing"
    prices = {str(p["offers"]["price"]) for p in products}
    assert "3500" in prices


def test_venom_product_schema_uses_printed_prices(client):
    html = _html(client, "/venom")
    products = _of_type(_json_ld(html), "Product")
    prices = {str(p["offers"]["price"]) for p in products}
    assert {"3500", "9500"} <= prices


def test_store_item_product_schema_matches_catalog_price(client):
    from sincor2 import storefront

    product = storefront.get_product("venom-security-review")
    assert product is not None and not product.get("price_hidden")
    # The price the page prints is price_display ("$9,500"); the
    # schema price must be that same figure, as a number.
    printed = product["price_display"]
    expected = printed.lstrip("$").replace(",", "")
    html = _html(client, "/store/venom-security-review")
    assert printed in html
    products = _of_type(_json_ld(html), "Product")
    assert products, "no Product schema on store item page"
    prices = {str(p["offers"]["price"]) for p in products}
    assert expected in prices


def test_price_hidden_store_item_emits_no_offer(client):
    # PARAHELION is price-hidden and its price is never printed in
    # writing; its store page must not leak a price through schema.
    html = _html(client, "/store/parahelion")
    for product in _of_type(_json_ld(html), "Product"):
        assert "offers" not in product


def test_pricing_faq_schema_matches_rendered_faq(client):
    html = _html(client, "/pricing")
    faqs = _of_type(_json_ld(html), "FAQPage")
    assert faqs, "no FAQPage schema on /pricing"
    questions = {e["name"] for e in faqs[0]["mainEntity"]}
    assert "How do I pay?" in questions
    for question in questions:
        assert question in html, f"schema question not rendered on page: {question}"


def test_venom_pilot_faq_schema_matches_rendered_faq(client):
    html = _html(client, "/venom/pilot")
    faqs = _of_type(_json_ld(html), "FAQPage")
    assert faqs, "no FAQPage schema on /venom/pilot"
    questions = {e["name"] for e in faqs[0]["mainEntity"]}
    assert "How does the credit work?" in questions
    for question in questions:
        assert question in html, f"schema question not rendered on page: {question}"


# ---------------------------------------------------------------------------
# C1/C2 — keyword phrases in copy
# ---------------------------------------------------------------------------


def test_venom_says_smart_contract(client):
    html = _html(client, "/venom").lower()
    assert "smart contract" in html


def test_marketplace_says_agent_marketplace_and_x402(client):
    html = _html(client, "/marketplace").lower()
    assert "agent marketplace" in html
    assert "x402" in html


# ---------------------------------------------------------------------------
# A3 — variant redirects
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "variant,target",
    [
        ("/partners/", "/partners"),
        ("/products/", "/products"),
        ("/store/", "/store"),
        ("/venom/", "/venom"),
        ("/antivenom/", "/antivenom"),
        ("/pricing/", "/pricing"),
        ("/seal/", "/seal"),
        ("/marketplace/", "/marketplace"),
        ("/products/p01-yield-aggregator/", "/products/p01-yield-aggregator"),
        ("/store/venom-security-review/", "/store/venom-security-review"),
    ],
)
def test_variant_redirects_301_to_live_target(client, variant, target):
    resp = client.get(variant)
    assert resp.status_code == 301, f"{variant} -> {resp.status_code}"
    location = resp.headers.get("Location", "")
    assert urlparse(location).path == target, f"{variant} -> {location}"
    assert client.get(target).status_code == 200


def test_bare_partner_path_stays_404_by_design(client):
    # NOT a redirect: /partner/<token> hosts private share-by-link
    # partner pages, and the bare path must not reveal the namespace.
    # This is the one audit A3 item deliberately not implemented.
    assert client.get("/partner").status_code == 404


# ---------------------------------------------------------------------------
# Scope change 2026-12-25 — connected @graph, Answer-First, llms-full,
# marketing cache headers
# ---------------------------------------------------------------------------


def _all_nodes(client, path):
    return _json_ld(_html(client, path))


def _node_by_id(nodes, node_id):
    for node in nodes:
        if isinstance(node, dict) and node.get("@id") == node_id:
            return node
    return None


def test_organization_graph_node_on_pricing(client):
    nodes = _all_nodes(client, "/pricing")
    org = _node_by_id(nodes, "https://getsincor.com/#organization")
    assert org is not None, "no #organization node on /pricing"
    assert org["@type"] == "Organization"
    assert org["name"] == "SINCOR Business Solutions LLC"
    assert org["address"]["addressLocality"] == "Clinton"
    assert org["address"]["postalCode"] == "52732"
    same_as = set(org.get("sameAs", []))
    assert "https://github.com/OrderofChaos33/SINCOR2" in same_as
    founder = _node_by_id(nodes, "https://getsincor.com/#founder")
    assert founder is not None, "no #founder node on /pricing"
    assert founder["name"] == "Court Paul Jansma"
    assert founder["worksFor"]["@id"] == "https://getsincor.com/#organization"


def test_product_offers_reference_organization_seller(client):
    for path in ("/pricing", "/venom", "/venom/pilot"):
        products = _of_type(_all_nodes(client, path), "Product")
        assert products, f"no Product node on {path}"
        for product in products:
            seller = product["offers"].get("seller", {})
            assert seller.get("@id") == "https://getsincor.com/#organization", (
                f"{path}: offer seller is not the #organization node"
            )


def test_seal_schema_binds_seal_term(client):
    nodes = _all_nodes(client, "/seal")
    seal = _node_by_id(nodes, "https://getsincor.com/#seal")
    assert seal is not None, "no #seal node on /seal"
    names = {seal.get("name"), seal.get("alternateName")}
    assert "Sealed Envelope Authorization Layer" in names
    assert "github.com" in seal.get("codeRepository", "")


@pytest.mark.parametrize(
    "path,snippet",
    [
        ("/venom", "VENOM by SINCOR is a smart contract security review service"),
        ("/seal", "SEAL (Sealed Envelope Authorization Layer) by SINCOR is"),
        ("/marketplace", "The SINCOR marketplace is an agent marketplace"),
        ("/antivenom", "blocks flagged content before it sends"),
    ],
)
def test_answer_first_blocks(client, path, snippet):
    assert snippet in _html(client, path)


def test_llms_full_txt(client):
    resp = client.get("/llms-full.txt")
    assert resp.status_code == 200
    body = resp.get_data(as_text=True)
    for needle in (
        "Sealed Envelope Authorization Layer",
        "EIP-712",
        "x402",
        "$3,500",
        "$9,500",
        "$19,500",
        "$60",
        "$96",
        "https://getsincor.com/seal",
        "https://getsincor.com/products",
        "https://getsincor.com/antivenom",
    ):
        assert needle in body, f"llms-full.txt missing: {needle}"
    # PARAHELION is never priced in writing; its undisclosed price
    # must not appear here or anywhere in this file.
    assert "$15,000" not in body


@pytest.mark.parametrize(
    "path",
    ["/pricing", "/venom", "/seal", "/marketplace", "/products", "/store",
     "/products/p01-yield-aggregator", "/store/venom-security-review"],
)
def test_public_marketing_cache_header(client, path):
    resp = client.get(path)
    assert resp.status_code == 200
    assert resp.headers.get("Cache-Control") == (
        "public, s-maxage=3600, stale-while-revalidate=86400"
    ), f"{path} Cache-Control: {resp.headers.get('Cache-Control')}"


@pytest.mark.parametrize("path", ["/login", "/api/obs/vitals", "/dashboard"])
def test_no_marketing_cache_header_off_scope(client, path):
    resp = client.get(path)
    assert "s-maxage" not in (resp.headers.get("Cache-Control") or "")


# ---------------------------------------------------------------------------
# llms.txt — plain-language facts for AI search
# ---------------------------------------------------------------------------


def test_llms_txt_carries_core_facts(client):
    resp = client.get("/llms.txt")
    assert resp.status_code == 200
    body = resp.get_data(as_text=True)
    for needle in (
        "human-in-the-loop control plane",
        "governance, verification, and settlement",
        "Sealed Envelope Authorization Layer",
        "$3,500",
        "$9,500",
        "https://getsincor.com/seal",
        "https://getsincor.com/products",
        "https://getsincor.com/pricing",
    ):
        assert needle in body, f"llms.txt missing: {needle}"

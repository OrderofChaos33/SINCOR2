"""Pricing page PayPal CTA tests (money-path fix, 2026-12-12).

Court's Dec 12 audit finding: /pricing promises PayPal but every CTA
routed to the /rail/pay x402 wallet pages, so a card-only buyer hit a
crypto wallet flow and bounced. The three platform plans on the page
(Starter / Professional / Enterprise) are the same tiers the store
catalog sells as P50, which records a PayPal subscription-plan
checkout per tier; pricing_page resolves those recorded links through
storefront.checkout_options and makes them the plans' primary CTA,
with the USDC rail page kept as the secondary link.

The seven packs on the page have NO PayPal link or plan anywhere in
the codebase, so their CTAs keep the existing pay_url routing (the
/checkout REST gate when configured, else /rail/pay). These tests pin
that too: no fabricated PayPal link may appear for a pack.
"""
from __future__ import annotations

import re

import pytest

PLAN_IDS = {
    "starter": "P-9NK58143K8388673GNL6UP5Y",
    "professional": "P-78E73556V7551753YNL6UQTI",
    "enterprise": "P-57H68938CJ153673PNL6URII",
}

PACK_SKUS = (
    "credentialing_launch",
    "chroma_compliance",
    "sadas_execution",
    "webbuilder_site",
    "digital_bi_template_pack",
    "digital_ai_agent_bundle",
    "digital_growth_forecast",
)


def _subscribe_url(plan_id: str) -> str:
    return (
        "https://www.paypal.com/webapps/billing/plans/subscribe"
        f"?plan_id={plan_id}"
    )


@pytest.fixture(scope="module")
def client():
    from sincor2.mvp_app import app

    app.config.update(TESTING=True)
    return app.test_client()


@pytest.fixture(scope="module")
def pricing_html(client):
    resp = client.get("/pricing")
    assert resp.status_code == 200
    return resp.get_data(as_text=True)


def _anchors(html: str) -> list[tuple[str, str]]:
    """(href, text) for every anchor on the page."""
    return [
        (m.group(1), re.sub(r"\s+", " ", m.group(2)).strip())
        for m in re.finditer(r'href="([^"]+)"[^>]*>([^<]*)', html)
    ]


def test_pricing_page_serves(client):
    resp = client.get("/pricing")
    assert resp.status_code == 200


@pytest.mark.parametrize("plan,plan_id", sorted(PLAN_IDS.items()))
def test_plan_primary_cta_is_the_recorded_paypal_plan(pricing_html, plan, plan_id):
    anchors = _anchors(pricing_html)
    url = _subscribe_url(plan_id)
    # The plan's PayPal subscribe link is on the page as a CTA...
    assert (url, "Subscribe with PayPal") in anchors
    # ...and the USDC rail page survives as the secondary option.
    assert (f"/rail/pay/rail-sub-{plan}", "or pay with USDC on Base →") in anchors
    # The wallet page is no longer the plan's primary CTA.
    assert (f"/rail/pay/rail-sub-{plan}", f"Start {plan.capitalize()}") not in anchors


def test_plan_links_match_store_catalog_resolution(pricing_html):
    """Drift guard: /pricing must render exactly the links the store
    resolves for P50, so the two pages can never disagree."""
    from sincor2.storefront import checkout_options, get_product

    product = get_product("agent-fleet-subscriptions")
    assert product is not None
    resolved = {
        opt["url"]
        for opt in checkout_options(product)
        if opt["kind"] == "paypal" and opt["enabled"]
    }
    assert resolved == {_subscribe_url(pid) for pid in PLAN_IDS.values()}
    for url in resolved:
        assert f'href="{url}"' in pricing_html


def test_page_carries_no_other_paypal_links(pricing_html):
    """Exactly the three recorded plan links: nothing fabricated for
    the packs (or anything else) may appear."""
    found = re.findall(r'href="(https://www\.paypal\.com[^"]*)"', pricing_html)
    assert sorted(found) == sorted(
        _subscribe_url(pid) for pid in PLAN_IDS.values()
    )


@pytest.mark.parametrize("sku", PACK_SKUS)
def test_pack_ctas_keep_existing_routing(pricing_html, sku):
    """Packs have no PayPal route in the codebase; with the REST rail
    unconfigured their CTA stays on the rail payment page (pay_url's
    /checkout preference when configured is pinned separately)."""
    assert f'href="/rail/pay/rail-pack-{sku}"' in pricing_html


def test_plan_paypal_links_helper_maps_each_plan():
    from sincor2.mvp_blueprints.pages import _plan_paypal_links

    links = _plan_paypal_links()
    assert links == {
        plan: _subscribe_url(plan_id) for plan, plan_id in PLAN_IDS.items()
    }


def test_plan_paypal_links_honor_store_env_override(client, monkeypatch):
    """The SINCOR_STORE_PAYPAL_P50_* env vars override the recorded
    links on /pricing exactly as they do on the store."""
    override = _subscribe_url("P-TESTOVERRIDE123")
    monkeypatch.setenv("SINCOR_STORE_PAYPAL_P50_STARTER", override)
    html = client.get("/pricing").get_data(as_text=True)
    assert f'href="{override}"' in html
    assert _subscribe_url(PLAN_IDS["starter"]) not in html
    # The other two plans are untouched by the starter override.
    assert _subscribe_url(PLAN_IDS["professional"]) in html
    assert _subscribe_url(PLAN_IDS["enterprise"]) in html


def test_pricing_falls_back_when_no_plan_links_resolve(client, monkeypatch):
    """If the catalog resolution ever yields nothing, the cards fall
    back to the pre-fix routing instead of rendering a dead button."""
    import sincor2.mvp_blueprints.pages as pages

    monkeypatch.setattr(pages, "_PLAN_PAYPAL_ENVS", {})
    html = client.get("/pricing").get_data(as_text=True)
    assert "Subscribe with PayPal" not in html
    assert 'href="/rail/pay/rail-sub-starter"' in html
    assert "Start Starter" in html

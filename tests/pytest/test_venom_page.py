"""VENOM page tests (founder-ordered deploy, 2026-11-16).

/venom serves the VENOM security-review arm's landing page
(templates/venom.html): the approved page export with the
founder-supplied banner inlined at the top as a base64 data URI.
These tests pin the route, the banner, and the page's CTAs.
"""
from __future__ import annotations

import pytest


@pytest.fixture(scope="module")
def client():
    from sincor2.mvp_app import app

    app.config.update(TESTING=True)
    return app.test_client()


@pytest.fixture(scope="module")
def venom_html(client):
    resp = client.get("/venom")
    assert resp.status_code == 200
    return resp.get_data(as_text=True)


def test_venom_page_serves(client):
    resp = client.get("/venom")
    assert resp.status_code == 200
    assert "VENOM" in resp.get_data(as_text=True)


def test_venom_page_has_founder_banner(venom_html):
    assert 'alt="VENOM Security by SINCOR Business Solutions"' in venom_html
    assert "data:image/jpeg;base64," in venom_html


def test_venom_page_keeps_approved_content(venom_html):
    assert "<video" in venom_html  # hero video, inlined in the export
    assert "Coverage" in venom_html
    # CTAs are pre-filled emails to the founder's inbox
    assert "court@getsincor.com" in venom_html
    assert len(venom_html) > 1_000_000  # the full page, not a stub


# ---- Listing floor (founder directive 2026-12-03, corrected): ----
# PARAHELION is the inquiry-only flagship; the Pilot ($3,500) and the
# Flagship Review ($9,500) are buyable; nothing under $3,500 is offered.


def test_venom_page_has_no_sub_3500_tiers(venom_html):
    # Checkout-consistency fix 2026-12-07 (§4a): ANTIVENOM Roving tier
    # names and prices (Sentinel $497 / Warden $1,497 / Apex $2,997)
    # are now public copy on this page — see
    # test_venom_page_roving_tiers_are_public below. What must still
    # never render: the Indie tier and the Roving PayPal plan IDs
    # (the catalog options stay unlisted).
    for gone in (
        "Indie Review",
        "Start an Indie Review",
        "$500–$1,500",
        "R9PDKK8FJJ65W",  # Indie BITE checkout link
        "P-03U19506VV3585142NMAW3HA",  # ANTIVENOM Sentinel plan
        "P-9HC01350EL644452DNMAW36A",  # ANTIVENOM Warden plan
        "P-4EG74993N9052081ENMAW4RQ",  # ANTIVENOM Apex plan
    ):
        assert gone not in venom_html, gone


def test_venom_page_roving_tiers_are_public(venom_html):
    # New canon (§4a, 2026-12-07): Roving is the ongoing patrol, sold
    # by the month at the three canon prices; the false denial is gone.
    assert "ANTIVENOM Roving is the ongoing patrol, sold by the month" in venom_html
    assert "Sentinel at $497" in venom_html
    assert "Warden at $1,497" in venom_html
    assert "Apex at $2,997" in venom_html
    assert "not sold separately or by the month" not in venom_html


def test_venom_page_pilot_and_flagship_are_buyable(venom_html):
    assert 'id="pricing"' in venom_html
    assert "Pilot Review" in venom_html
    assert "$3,500" in venom_html
    assert "https://www.paypal.com/ncp/payment/KDEQPUQKQH46W" in venom_html
    assert "Flagship Review" in venom_html
    assert "$9,500" in venom_html
    assert "https://www.paypal.com/ncp/payment/MABLHBCRCRWWS" in venom_html


def test_venom_page_parahelion_section(venom_html):
    assert "PARAHELION" in venom_html
    assert 'id="parahelion"' in venom_html
    assert "SINCOR-certified and signed by the reviewing team" in venom_html
    assert "nested swarm" in venom_html.lower()
    assert "roving fixer agents" in venom_html
    assert "24/7 ongoing security support" in venom_html
    assert "12 months" in venom_html


def test_venom_page_ask_now_cta(venom_html):
    assert "Ask now" in venom_html
    assert "subject=Parahelion%20%E2%80%94%20meeting%20request" in venom_html


def test_venom_page_never_shows_parahelion_price(venom_html):
    assert "33,000" not in venom_html
    assert "33000" not in venom_html


def test_venom_hero_cta_is_the_free_scan(venom_html):
    # Founder directive 2026-12-03: the hero CTA is the free public
    # scan — upload code, get a rating and the recommended fixes.
    assert '<a class="btn btn-gold" href="/scan">Run the free scan</a>' in venom_html


def test_venom_parahelion_copy_allows_entry_engagements(venom_html):
    # Part C alignment (2026-12-03): PARAHELION is the complete
    # engagement above the Pilot/Flagship entry engagements — the
    # copy must not claim it is the only way to buy SINCOR security.
    assert "There are no tiers anymore" not in venom_html
    assert "sold exactly one way" not in venom_html
    assert "The Pilot and Flagship reviews below are the entry engagements" in venom_html


# ---- Tier contents redefined (founder directive 2026-12-03): ----
# Pilot = the deep scan + certification + the complete technical
# manual + the fix + the completeness guarantee*. Flagship = Pilot +
# coverage on post-fix exploits* + ongoing protection*. PARAHELION =
# the max value stack. Setup is included on all plans ($5,000 value).


def test_venom_page_pilot_is_deep_scan_plus_manual(venom_html):
    assert "The complete deep scan" in venom_html
    assert "complete technical manual" in venom_html
    assert "what it is, why it matters, how it would be exploited" in venom_html
    assert "SINCOR certification" in venom_html
    assert "The fix included" in venom_html
    assert "Completeness guarantee*" in venom_html


def test_venom_page_flagship_adds_coverage_and_protection(venom_html):
    assert "Everything in the Pilot" in venom_html
    assert "Post-fix exploit coverage*" in venom_html
    assert "Ongoing protection*" in venom_html
    # "Insurance" is not a word the sales copy uses (panel fix,
    # 2026-12-03) — Coverage is the contractual commitment in Terms 19.
    assert "Post-fix exploit insurance" not in venom_html
    assert "Insurance on post-fix" not in venom_html


def test_venom_page_setup_included_on_all_plans(venom_html):
    assert "Setup included" in venom_html
    assert "$5,000 value" in venom_html


def test_venom_page_parahelion_max_value_stack(venom_html):
    assert "complete technical manual" in venom_html
    assert "Post-fix exploit coverage*" in venom_html
    assert "fortress coverage" in venom_html
    assert "No monthly limits, no additional costs*" in venom_html
    # Re-scans run against the code submitted each quarter (Terms 19.8).
    assert "against the code submitted each quarter" in venom_html
    assert "KYA agent identity and authorization" in venom_html
    assert "SEAL settlement envelopes" in venom_html
    assert "OFAC and compliance screening" in venom_html
    assert "Quarterly deep re-scans" in venom_html
    assert "Completeness guarantee*" in venom_html


def test_venom_page_panel_copy_fixes(venom_html):
    # Panel fixes (2026-12-03): premise line never says "small";
    # ungrounded credential pills are gone; Pilot scope anchor and
    # the delivery-anchored credit clock render; PoC claims cover
    # ranked findings only, suspicions are claimed as suspicions.
    assert "precise, patient, and dangerous exactly once" in venom_html
    assert "small, precise" not in venom_html
    assert "Glamsterdam" not in venom_html
    assert "EIP-8037" not in venom_html
    assert "One bounded system: up to 1,500 lines of Solidity, or 1 core protocol module, fixed in writing before work begins" in venom_html
    assert "scope call" not in venom_html
    assert "within 30 days of Pilot delivery" in venom_html
    assert "twelve months of nested defensive swarms" in venom_html
    assert "every ranked finding PoC-tested" in venom_html
    assert "every one PoC-tested" not in venom_html
    # Claims-truth pass (2026-12-09): the unverifiable 76/226/100% record
    # numbers are gone; the stats bar carries only figures the repo backs.
    assert "Settlements executed on SINCOR's own A2A marketplace" in venom_html
    assert "76 hunts" not in venom_html
    assert "226 findings" not in venom_html


def test_venom_page_terms_markers_render_quietly(venom_html):
    # The *see terms marker: a small "*" beside the claims and a
    # tiny-print key line — never limitation language in the sales copy.
    assert "*See terms." in venom_html
    assert "voids" not in venom_html
    assert "exact steps" not in venom_html.lower()

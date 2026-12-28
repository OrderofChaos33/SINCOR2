"""Education Center tests for the /products page.

Founder order 2026-12-28: the products listing page is off and
/products serves the SINCOR Education Center instead. The hub template
(templates/products.html) renders every document from
docs/education-center/ as an anchored section; the fragments under
templates/education/ are generated from those .md sources by
tools/build_education_center.py.

These tests pin that replacement: the Education Center is what
/products serves, the old listing copy is gone from the page, every
one of the 25 documents is present as a section, and the pricing
section carries only canonical prices.
"""
from __future__ import annotations

import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))
SRC = ROOT / "src"
if str(SRC) not in sys.path:
    sys.path.insert(0, str(SRC))

# One anchored section per document in docs/education-center/.
SECTION_IDS = [
    "edu-readme",
    "edu-onboarding-business",
    "edu-onboarding-agent-operators",
    "edu-partners",
    "edu-how-to-first-marketplace-task",
    "edu-how-to-settlement-and-proof-of-work",
    "edu-how-to-partner-split",
    "edu-how-to-antivenom-install-and-license",
    "edu-how-to-seal-authorization",
    "edu-how-to-findings-and-disclosure",
    "edu-agent-guides-registration-and-identity",
    "edu-agent-guides-task-lifecycle",
    "edu-agent-guides-reputation-and-sanctions",
    "edu-agent-guides-axm-credit-rules",
    "edu-agent-guides-mcp-server",
    "edu-agent-guides-a2a-protocol",
    "edu-tutorials-first-seal-protected-payment",
    "edu-tutorials-first-marketplace-task",
    "edu-tutorials-partner-referral-first-split",
    "edu-glossary",
    "edu-site-map",
    "edu-links",
    "edu-faq",
    "edu-troubleshooting",
    "edu-misc",
    "edu-pricing",
]


def _render(name: str) -> str:
    pytest.importorskip("flask")
    from flask import Flask, render_template
    from sincor2.onchain.constants import AXIOM_TOKEN, SINC_TOKEN
    from sincor2.social_links import SOCIAL_LINKS

    app = Flask(
        __name__,
        template_folder=str(ROOT / "templates"),
        static_folder=str(ROOT / "static"),
    )

    @app.context_processor
    def _inject():
        return {
            "sinc_token": SINC_TOKEN,
            "axiom_token": AXIOM_TOKEN,
            "treasury_address": "0x09E2891432827D8835d2E9b83B25e2a5ba9612Ac",
            "social_links": SOCIAL_LINKS,
            "is_admin": False,
            "admin_username": "",
            "is_customer": False,
            "username": "",
        }

    with app.app_context():
        return render_template(
            name,
            sinc_spot_usd=None,
            sinc_spot_label="$0.15 floor",
            walletconnect_project_id="",
        )


def test_products_page_is_the_education_center():
    body = _render("products.html")
    assert "Education Center" in body
    assert "<title>Education Center | SINCOR</title>" in body


def test_every_education_document_is_a_section():
    body = _render("products.html")
    for section_id in SECTION_IDS:
        assert f'id="{section_id}"' in body, section_id


def test_old_products_listing_copy_is_gone():
    body = _render("products.html")
    assert "32 listings" not in body
    assert "The product suite" not in body
    assert "One engine." not in body


def test_glossary_content_present():
    body = _render("products.html")
    assert "Sealed Envelope Authorization Layer" in body


def test_pricing_section_carries_canon_prices():
    body = _render("products.html")
    for price in ("$3,500", "$9,500", "$19,500", "$497", "$1,497",
                  "$2,997", "$60 per year", "$96 per device per year"):
        assert price in body, price
    # PARAHELION is named in the pricing table but never priced.
    assert "PARAHELION" in body
    assert "$15,000" not in body


def test_no_em_dash_in_education_copy():
    body = _render("products.html")
    # The shared footer/nav predate this page; check the education
    # sections only by scanning the hub shell and fragments on disk.
    hub = (ROOT / "templates" / "products.html").read_text(encoding="utf-8")
    assert "—" not in hub
    for fragment in (ROOT / "templates" / "education").glob("*.html"):
        assert "—" not in fragment.read_text(encoding="utf-8"), fragment.name
    assert body  # rendered page exists

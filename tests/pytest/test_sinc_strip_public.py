"""SINC was shut down on 2026-12-07 (founder token decision) and stripped
from the public site on 2026-12-13 (founder order): no public page,
partial, or static text file may carry a SINC token reference anymore.

"SINC reference" = the standalone token name (word-boundary, so the
company name SINCOR never matches), "$SINC", or the SINC contract
address. Login-gated operator consoles and internal admin pages are out
of scope for this test; they are not public visuals.
"""
from __future__ import annotations

import re
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))
SRC = ROOT / "src"
if str(SRC) not in sys.path:
    sys.path.insert(0, str(SRC))

# Case-sensitive on purpose: public copy writes the token as "SINC".
# Lowercase hits are code identifiers (sinc_token, sinc_address,
# sinc-access plan keys), which are not public copy and stay untouched.
SINC_REF = re.compile(
    r"(?<![A-Za-z])SINC(?![A-Za-z])"
    r"|\$SINC"
    r"|0xe1D836087F6573b665d25CE088793E916D7892f8"
)

# Public templates: every template the production app renders to
# anonymous visitors, plus shared partials and public templates not
# currently routed. buy.html / checkout.html are excluded: their only
# match is the company logo markup "SINC<span>OR</span>", which renders
# as SINCOR.
PUBLIC_TEMPLATES = (
    "_brand.html",
    "_pro_footer.html",
    "_pro_nav.html",
    "_social_links.html",
    "_tf_badge.html",
    "audit_express.html",
    "axiom.html",
    "blog_index.html",
    "blog_post.html",
    "buy_tokens.html",
    "contact.html",
    "docs.html",
    "earn.html",
    "error.html",
    "genesis_gate.html",
    "home.html",
    "hook_recover.html",
    "index.html",
    "live.html",
    "login.html",
    "marketplace.html",
    "my_orders.html",
    "onboarding.html",
    "payment_cancel.html",
    "payment_success.html",
    "pitch.html",
    "pricing.html",
    "product_enterprise.html",
    "product_intel.html",
    "product_professional.html",
    "product_report.html",
    "product_starter.html",
    "products.html",
    "privacy.html",
    "refer.html",
    "refunds.html",
    "register.html",
    "register_agent.html",
    "sales.html",
    "seal.html",
    "seal_check.html",
    "security.html",
    "shield.html",
    "sin-airdrop.html",
    "sinc_acceptance.html",
    "sinc_gateway.html",
    "sitemap.html",
    "store_index.html",
    "store_product.html",
    "terms.html",
    "toa.html",
    "token_canon.html",
    "venom.html",
    "venom_pilot.html",
    "vertical_webbuilder.html",
    "whitepaper.html",
    "x402_live.html",
)

PUBLIC_STATIC_TEXT = ("static/llms.txt", "static/ai.txt")


@pytest.mark.parametrize("name", PUBLIC_TEMPLATES)
def test_public_template_has_no_sinc_reference(name: str) -> None:
    path = ROOT / "templates" / name
    if not path.exists():
        pytest.skip(f"{name} not present")
    src = path.read_text(encoding="utf-8")
    hits = [m.group(0) for m in SINC_REF.finditer(src)]
    assert not hits, (name, hits[:5])


@pytest.mark.parametrize("rel", PUBLIC_STATIC_TEXT)
def test_public_static_text_has_no_sinc_reference(rel: str) -> None:
    path = ROOT / rel
    if not path.exists():
        pytest.skip(f"{rel} not present")
    src = path.read_text(encoding="utf-8")
    hits = [m.group(0) for m in SINC_REF.finditer(src)]
    assert not hits, (rel, hits[:5])


def test_core_public_pages_render_without_sinc() -> None:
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

    pages = (
        "home.html",
        "sinc_gateway.html",
        "refer.html",
        "earn.html",
        "axiom.html",
        "whitepaper.html",
        "docs.html",
        "sitemap.html",
        "genesis_gate.html",
        "hook_recover.html",
    )
    with app.app_context():
        for name in pages:
            body = render_template(
                name,
                sinc_spot_usd=None,
                sinc_spot_label="",
                walletconnect_project_id="",
                pool_stats={},
                launch_at="",
                genesis_count=0,
            )
            assert not SINC_REF.search(body), name

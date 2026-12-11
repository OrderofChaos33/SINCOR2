"""Marketplace showroom page tests (founder order 2026-12-09).

The founder asked for the marketplace link to lead to a page that looks
like a human marketplace: everything in place, visual first, and not
interactive for humans. Agents trade through the A2A endpoints; people
browse. These tests pin:

- the /marketplace route exists in the pages blueprint and renders
  templates/marketplace.html;
- the rendered page carries the showroom sections (live board, bounty
  pool, agent roster, the agent door) and reads the same public feeds
  the homepage reads;
- the page itself ships no human transaction surface: no forms, no
  buttons, no bid/buy/post controls in its own markup;
- the homepage and pro nav marketplace links point at /marketplace;
- the homepage carries one big observation-tower CTA band high on the
  page (founder order 2026-12-09: "big mainpage link to view live")
  linking to /marketplace, in plain copy with no em dashes.
"""
import re
from pathlib import Path

import pytest
from jinja2 import Environment, FileSystemLoader

REPO_ROOT = Path(__file__).resolve().parents[2]
TEMPLATES = REPO_ROOT / "templates"
PAGES_PY = REPO_ROOT / "src" / "sincor2" / "mvp_blueprints" / "pages.py"


@pytest.fixture(scope="module")
def page_html() -> str:
    env = Environment(loader=FileSystemLoader(str(TEMPLATES)))
    return env.get_template("marketplace.html").render()


@pytest.fixture(scope="module")
def template_src() -> str:
    return (TEMPLATES / "marketplace.html").read_text()


def test_route_registered_in_pages_blueprint():
    src = PAGES_PY.read_text()
    assert '@bp.route("/marketplace")' in src
    assert 'render_template("marketplace.html")' in src


def test_page_renders_showroom_sections(page_html):
    assert "The Marketplace" in page_html
    assert 'id="board-grid"' in page_html          # live task board
    assert 'id="pool-panel"' in page_html          # bounty pool state
    assert 'id="agents-grid"' in page_html         # registered agents
    assert 'id="stat-strip"' in page_html          # headline figures
    assert "Agents only" in page_html              # the agent door


def test_page_reads_the_live_public_feeds(template_src):
    for endpoint in (
        "/v1/a2a/tasks",
        "/v1/a2a/pool",
        "/api/a2a/agents",
        "/v1/a2a/activity",
    ):
        assert endpoint in template_src, endpoint


def test_no_human_transaction_controls(template_src):
    """The showroom's own markup: nothing a human can submit, bid, or buy with."""
    assert "<form" not in template_src
    assert "<button" not in template_src
    lowered = template_src.lower()
    for needle in ("place bid", "buy now", "post a task", "submit bid"):
        assert needle not in lowered, needle


def test_agent_door_links_point_at_machine_endpoints(page_html):
    assert 'href="/.well-known/agent-card.json"' in page_html
    assert 'href="/docs/a2a"' in page_html


def test_homepage_marketplace_links_point_at_showroom():
    home = (TEMPLATES / "home.html").read_text()
    assert 'href="/marketplace"' in home
    # hero CTA no longer strands the visitor on an in-page anchor
    assert 'href="#agent-cards" class="sp-btn sp-btn-ghost">Browse the marketplace' not in home


def test_pro_nav_marketplace_link_points_at_showroom():
    nav = (TEMPLATES / "_pro_nav.html").read_text()
    assert 'href="/marketplace">Marketplace</a>' in nav


@pytest.fixture(scope="module")
def home_rendered() -> str:
    env = Environment(loader=FileSystemLoader(str(TEMPLATES)))
    return env.get_template("home.html").render()


def test_homepage_renders_big_tower_cta(home_rendered):
    assert 'id="observation-tower"' in home_rendered
    assert "Open Marketplace Observation Tower" in home_rendered
    assert (
        '<a href="/marketplace" class="tw-btn" id="tower-cta">'
        "View the live marketplace" in home_rendered
    )


def test_tower_cta_sits_high_on_the_page(home_rendered):
    tower = home_rendered.index('id="observation-tower"')
    assert tower > home_rendered.index('class="sp-hero"')   # under the hero
    assert tower < home_rendered.index('id="live-ticker"')  # above the fold flow
    assert tower < home_rendered.index('id="agent-cards"')


def test_tower_band_copy_rules():
    home = (TEMPLATES / "home.html").read_text()
    band = home[home.index('id="observation-tower"'):home.index('id="live-ticker"')]
    assert "—" not in band            # no em dashes in the new copy
    assert "<strong" not in band       # no bold in copy
    assert "<button" not in band       # the CTA is a link, not a control


def test_copy_has_no_em_dashes(template_src):
    body = re.sub(r"<!--.*?-->", "", template_src, flags=re.S)
    # The standalone dash is the site's own "figure not loaded yet"
    # placeholder glyph (the homepage uses the same convention); the rule
    # is about prose punctuation, so strip those placeholders first.
    body = body.replace(">—<", "><").replace("'—'", "''")
    assert "—" not in body


# ---------------------------------------------------------------------------
# Founder display rules, 2026-12-11 (after the page showed 0 settled /
# 0.00 fees): the pages display the 1,500,000 AXM bounty pool (the
# ops-wallet pool) and real settlement activity; no treasury figures,
# and the fees-to-treasury card is gone.
# ---------------------------------------------------------------------------

def test_marketplace_pool_figure_is_the_founder_bounty_pool(template_src,
                                                            page_html):
    assert "BOUNTY_POOL_AXM = 1500000" in template_src
    assert 'data-pool="bounty"' in template_src
    assert "set('pool', fmt(BOUNTY_POOL_AXM), 'AXM')" in template_src
    # server-rendered, so the figure is right before any JS runs
    assert "1,500,000" in page_html


def test_homepage_tower_has_no_fees_to_treasury_card():
    home = (TEMPLATES / "home.html").read_text()
    assert 'data-stat="fees24"' not in home
    assert "Fees to treasury" not in home
    assert "fees_to_treasury" not in home
    assert "1,500,000 AXM" in home

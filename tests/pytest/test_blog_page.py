"""Blog page tests (founder-ordered build, 2026-12-10).

/blog is a view-only index of articles, updates, and press releases;
posts live as data in sincor2.blog_posts and render at /blog/<slug>.
The first post is the memory-protection article (2026-12-10). Pinned
here: both routes serve, the index lists the post newest first with
date, headline, summary, and link, the post page carries the full
article body with its facts, figures, hedges, and sources, unknown
slugs 404, and neither page carries a form, a comment surface, a
treasury claim, or a $SINC reference.
"""
from __future__ import annotations

import pytest

HEADLINE = (
    "The industry standard, and the absolute maximum anyone has "
    "ever built.. for keeping memory from being rewritten"
)


@pytest.fixture(scope="module")
def client():
    from sincor2.mvp_app import app

    app.config.update(TESTING=True)
    return app.test_client()


@pytest.fixture(scope="module")
def index_html(client):
    resp = client.get("/blog")
    assert resp.status_code == 200
    return resp.get_data(as_text=True)


@pytest.fixture(scope="module")
def post_html(client):
    import html as html_lib

    resp = client.get("/blog/memory-protection")
    assert resp.status_code == 200
    # Unescape entities (e.g. &#39;) so assertions read the text as a
    # browser renders it.
    return html_lib.unescape(resp.get_data(as_text=True))


def test_blog_index_serves(client):
    resp = client.get("/blog")
    assert resp.status_code == 200


def test_blog_post_serves(client):
    resp = client.get("/blog/memory-protection")
    assert resp.status_code == 200


def test_blog_unknown_slug_404s(client):
    resp = client.get("/blog/no-such-post")
    assert resp.status_code == 404


def test_index_lists_first_post(index_html):
    assert HEADLINE in index_html
    assert "December 10, 2026" in index_html
    assert 'href="/blog/memory-protection"' in index_html
    # The summary shown on the index card.
    assert "Tamper-proof does not exist." in index_html


def test_index_is_newest_first():
    from sincor2.blog_posts import POSTS

    dates = [p["date"] for p in POSTS]
    assert dates == sorted(dates, reverse=True)


def test_post_renders_full_article(post_html):
    assert HEADLINE in post_html
    assert "By Court Paul Jansma, SINCOR Business Solutions" in post_html
    for section in (
        "The five layers",
        "Two different jobs",
        "The industry standard",
        "The absolute maximum",
        "What does not work",
        "What one person can actually run",
        "Honest limits",
    ):
        assert section in post_html, section


def test_post_keeps_facts_figures_and_hedges(post_html):
    for needle in (
        "Guardtime's KSI has been in production for the Estonian "
        "government since 2008",
        "over one million patient health records",
        "over 100,000 land titles reported on the system by April 2017",
        "3 of 7 crypto officers",
        "5 of 7",
        "21 terabytes of public code",
        "150 to 300 meters inside a mountain",
        "The exact document count is disputed.",
        "reached end of support on July 31, 2025",
        "roughly 90 percent of the cryptographic guarantee",
        "about $0 to $25 a month, plus $50 to $150 one time for hardware",
        "roughly $150 to $350 up front, under $5 a month running",
        "An instruction is policy, not a mechanism.",
        "No published total price exists for Estonia's KSI",
        "not live-verified quotes",
    ):
        assert needle in post_html, needle


def test_post_links_the_full_study(post_html):
    assert (
        "https://muse.ai/s/memory-protection-industry-d6919669-"
        "lxh72xqhxcqxir5/4mXP-r5GjGQsAEQet0eNXOLpyablS4faQLQGhq0YcEY"
    ) in post_html


def test_blog_is_view_only(index_html, post_html):
    for html in (index_html, post_html):
        assert "<form" not in html
        assert "comment" not in html.lower()


def test_blog_claims_discipline(index_html, post_html):
    for html in (index_html, post_html):
        assert "$SINC" not in html
        assert "backed by treasury" not in html.lower()
        assert "treasury balance" not in html.lower()


def test_blog_in_sitemap_xml(client):
    resp = client.get("/sitemap.xml")
    assert resp.status_code == 200
    body = resp.get_data(as_text=True)
    assert "/blog</loc>" in body
    assert "/blog/memory-protection</loc>" in body


def test_nav_links_blog(client):
    resp = client.get("/")
    assert resp.status_code == 200
    assert 'href="/blog"' in resp.get_data(as_text=True)


# --- Agent spend mandate article (2026-12-15) --------------------------------

MANDATE_SLUG = "agent-spend-mandate"
MANDATE_HEADLINE = "Your agent has a spending limit. It does not have a mandate."


@pytest.fixture(scope="module")
def mandate_html(client):
    import html as html_lib

    resp = client.get(f"/blog/{MANDATE_SLUG}")
    assert resp.status_code == 200
    return html_lib.unescape(resp.get_data(as_text=True))


def test_mandate_post_serves(client, mandate_html):
    assert MANDATE_HEADLINE in mandate_html
    for section in (
        "What a spend mandate contains",
        "Why typed-data signatures help",
        "What SEAL does, and what it does not",
        "Questions to ask any vendor that moves agent money",
        "Where to start if you run agents that pay",
        "Honest limits",
    ):
        assert section in mandate_html, section


def test_mandate_post_is_newest_on_index(client):
    html = client.get("/blog").get_data(as_text=True)
    assert f'href="/blog/{MANDATE_SLUG}"' in html
    assert "December 15, 2026" in html
    # Newest first: the mandate article is listed before memory-protection.
    assert html.index(MANDATE_SLUG) < html.index("memory-protection")


def test_mandate_post_makes_no_unearned_claims(mandate_html):
    for needle in (
        "SEAL holds no execution path, does not custody funds, and no "
        "contract is deployed for the demo",
        "No independent audit of SEAL is claimed.",
        "store credit only, not cash, tokens, or investment returns",
    ):
        assert needle in mandate_html, needle
    low = mandate_html.lower()
    assert "$sinc" not in low
    assert "<form" not in low


def test_sitemap_lists_rewards_and_mandate_post(client):
    body = client.get("/sitemap.xml").get_data(as_text=True)
    assert "/rewards</loc>" in body
    assert f"/blog/{MANDATE_SLUG}</loc>" in body

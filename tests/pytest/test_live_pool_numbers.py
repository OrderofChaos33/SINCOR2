"""Live pool numbers on public pages (founder order, 2026-12-10).

The site used to hardcode its marketplace figures ("302 settlements",
"20,000 AXM bounty pool"). Those numbers now come from the in-process
bounty pool ledger at request time: ``BountyPool.summary()`` counts
settlements (allocations in the terminal ``spent`` state), total
allocations, and AXM paid out / funded, the pages server-render it,
and ``GET /v1/a2a/pool/summary`` serves the same counters so the
pages can keep refreshing while open. These tests pin the wiring
against a fixture pool with known state, and pin that the stale
hardcoded figures stay gone.
"""
from __future__ import annotations

from pathlib import Path

import pytest

TEMPLATES = Path(__file__).resolve().parents[2] / "templates"

# Fixture pool state built by the fixture below:
#   funded 12,345 AXM; 7 allocations; 5 spent (11.25 + 22.50 + 3 + 4
#   + 5 = 45.75 AXM paid out); 1 released; 1 still open (7 AXM).
SPEND_AMOUNTS = [11.25, 22.50, 3.0, 4.0, 5.0]
RELEASE_AMOUNT = 6.0
OPEN_AMOUNT = 7.0


@pytest.fixture(scope="module")
def client():
    from sincor2.mvp_app import app

    app.config.update(TESTING=True)
    return app.test_client()


@pytest.fixture
def fixture_pool(tmp_path):
    from sincor2.a2a_bounty_pool import reset_bounty_pool

    pool = reset_bounty_pool(
        path=str(tmp_path / "pool.json"), reserve_axm=12_345)
    # A fresh ledger auto-funds the full configured reserve on boot;
    # fund explicitly only if that did not happen.
    if pool.status()["funded_axm"] == 0:
        pool.fund(12_345)
    allocs = [
        pool.allocate(f"task-{i}", amount)
        for i, amount in enumerate(SPEND_AMOUNTS)
    ]
    for alloc in allocs:
        pool.spend(alloc["allocation_id"])
    released = pool.allocate("task-released", RELEASE_AMOUNT)
    pool.release(released["allocation_id"])
    pool.allocate("task-open", OPEN_AMOUNT)
    yield pool
    # Leave a clean empty pool behind for other suites.
    reset_bounty_pool(path=str(tmp_path / "pool-after.json"),
                      reserve_axm=0)


def test_pool_summary_counts_fixture_state(fixture_pool):
    summary = fixture_pool.summary()
    assert summary["settlements_executed"] == 5
    assert summary["allocations_total"] == 7
    assert summary["paid_out_axm"] == pytest.approx(45.75)
    assert summary["funded_axm"] == pytest.approx(12_345)
    assert summary["open_allocations"] == 1
    assert summary["available_axm"] == pytest.approx(
        12_345 - 45.75 - OPEN_AMOUNT)
    assert summary["ledger"] == "offchain-axm"


def test_pool_summary_route_matches_store(client, fixture_pool):
    resp = client.get("/v1/a2a/pool/summary")
    assert resp.status_code == 200
    data = resp.get_json()
    assert data["settlements_executed"] == 5
    assert data["allocations_total"] == 7
    assert data["paid_out_axm"] == pytest.approx(45.75)
    assert data["funded_axm"] == pytest.approx(12_345)


def test_venom_page_renders_live_counts(client, fixture_pool):
    html = client.get("/venom").get_data(as_text=True)
    # The live stats bar carries the fixture pool's real numbers.
    assert ('<p class="stat-num" data-pool-stat="settlements_executed">'
            "5</p>") in html
    assert ('<p class="stat-num" data-pool-stat="allocations_total">'
            "7</p>") in html
    assert "12,345" in html  # funded AXM, comma-formatted
    assert "45.75" in html   # AXM paid out
    # The stale hardcoded figures are gone from the rendered page.
    assert "302 settlements" not in html
    assert "20,000 AXM" not in html


def test_shield_page_renders_live_counts(client, fixture_pool):
    html = client.get("/shield").get_data(as_text=True)
    assert ('<span data-pool-stat="settlements_executed">5</span>'
            " verified settlements") in html
    assert ('<span data-pool-stat="allocations_total">7</span>'
            " bounty allocations") in html
    assert "12,345" in html
    assert "302 verified settlements" not in html
    assert "1,407" not in html
    assert "20,000" not in html


def test_home_page_renders_founder_bounty_pool_figure(client, fixture_pool):
    # Founder order 2026-12-11: the homepage bounty-pool displays carry
    # the 1,500,000 AXM bounty pool (the ops-wallet pool), NOT the pool
    # ledger's funded_axm — crediting the ledger is a separate
    # founder-gated step. The fixture ledger's funded figure must not
    # leak onto the homepage's bounty pool displays.
    # /?inner=1 always renders the real homepage (launch-gate bypass).
    html = client.get("/?inner=1").get_data(as_text=True)
    assert "1,500,000" in html
    assert "12,345" not in html
    assert "20,000 AXM" not in html


def test_templates_carry_no_hardcoded_pool_figures():
    venom = (TEMPLATES / "venom.html").read_text(encoding="utf-8")
    shield = (TEMPLATES / "shield.html").read_text(encoding="utf-8")
    home = (TEMPLATES / "home.html").read_text(encoding="utf-8")
    # "20,000" can never appear inside the templates' base64 payloads
    # (comma is outside the base64 alphabet), so a raw scan is exact.
    assert "302 settlements" not in venom
    assert "20,000" not in venom
    assert "302" not in shield
    assert "20,000" not in shield
    assert "1,407" not in shield
    # The homepage keeps one unrelated "20,000 emails/month" plan
    # quota; the pool figure itself must never be hardcoded there.
    assert "20,000 AXM" not in home

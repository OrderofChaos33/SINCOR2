"""Front-door bundle (founder order 2026-12-01): three discovery fixes
that unblock OUTSIDE agents, packaged from the Deliverables Max-Value
ledger (group-x402-a2a.md).

  PKG-41-A  The x402 URL advertised to the Bazaar declares
            `POST /x402/<resource_id>`, but the route only accepted GET
            — a standard x402 client following discovery literally got
            a 405 on step one. The resource URL now accepts the POST
            paid call it advertises (delegated to the exact
            /api/paid/<resource_id> leader flow), and every 402 body
            names the working fulfillment endpoint (`paid_endpoint`).

  PKG-42-A  `kya-trust-score` was sellable only via the x402 rail: it
            was absent from the agent card's skills and the A2A quote
            table answered -32602 Unknown skill. It is now a first-class
            SINCOR_SKILLS entry (card + quote + price engine), priced
            at 3x the sanctions micro-read — the same 3:1 ratio the
            x402 rail charges ($0.015 vs $0.005).

  PKG-43-A  GET /v1/a2a/pool returned the full allocation ledger
            (~4.47 MB live, 15k+ records) and ignored every query
            param. Default is now the scalar summary + the first page
            of allocations (per_page=20) + a `full_ledger_url`;
            ?full=1 preserves the exact legacy payload for auditors.

Run: PYTHONPATH=src:. <venv>/python -m pytest \
  tests/pytest/test_front_door_bundle.py -q
"""
from __future__ import annotations

import pytest
from flask import Flask

WALLET = "0x" + "11" * 20
ZERO_ADDR = "0x" + "00" * 20


# ---------------------------------------------------------------------------
# Fixtures
# ---------------------------------------------------------------------------

@pytest.fixture()
def x402_db(tmp_path, monkeypatch):
    """Point the x402 SQLite store at a throwaway DB for the test."""
    import sincor2.x402_payments as x402

    db = tmp_path / "orders.db"
    monkeypatch.setenv("ORDERS_DB_PATH", str(db))
    x402.init_x402_db()
    return db


@pytest.fixture()
def paid_client(x402_db):
    """Minimal Flask app with ONLY the mvp billing blueprint registered
    (import-order pattern from test_x402_paid_surface_fixes)."""
    import sincor2.mvp_app  # noqa: F401  (import order matters)
    from sincor2.mvp_blueprints import billing as billing_mod

    app = Flask("front_door_x402")
    app.register_blueprint(billing_mod.bp)
    app.config.update(TESTING=True)
    return app.test_client()


@pytest.fixture()
def a2a_client():
    """A2A integration blueprint (agent card + quote), B44 pattern."""
    from sincor2 import a2a_integration as ai
    from sincor2.free_ration import daily_ration_tracker

    ai._free_quota_tracker._store.clear()
    daily_ration_tracker.clear()
    app = Flask("front_door_a2a")
    app.register_blueprint(ai.A2ARouter().blueprint)
    app.config.update(TESTING=True)
    yield app.test_client()
    ai._free_quota_tracker._store.clear()
    daily_ration_tracker.clear()


@pytest.fixture()
def market_client(tmp_path, monkeypatch):
    """Inbound marketplace app with an isolated bounty pool holding
    25 allocations of 1 AXM each (error-envelope fixture pattern)."""
    from sincor2.a2a_inbound import register as register_inbound
    from sincor2.a2a_inbound import reset_fabric

    reset_fabric()
    monkeypatch.setenv("SINCOR_A2A_TASKS_PATH", str(tmp_path / "tasks.json"))
    monkeypatch.setenv(
        "SINCOR_BOUNTY_POOL_PATH", str(tmp_path / "pool.json"))
    from sincor2.a2a_bounty_pool import bounty_pool, reset_bounty_pool

    pool = reset_bounty_pool(
        path=str(tmp_path / "pool.json"), reserve_axm=1000.0)
    # A fresh ledger auto-funds the full configured reserve on boot.
    assert pool.status()["funded_axm"] == 1000.0
    for i in range(25):
        pool.allocate(f"task-{i:02d}", 1.0, reason="front-door test")
    assert bounty_pool() is pool
    app = Flask("front_door_market")
    register_inbound(app)
    app.config.update(TESTING=True)
    return app.test_client()


# ---------------------------------------------------------------------------
# PKG-41-A: the advertised x402 URL accepts the paid call it advertises
# ---------------------------------------------------------------------------

def test_post_to_resource_url_is_not_405(paid_client):
    """POST /x402/<id> with a valid body reaches the paid flow: the
    Wave 1 free ration serves the sanctions screen with no token."""
    resp = paid_client.post(
        "/x402/wallet-sanctions-screen", json={"address": ZERO_ADDR})
    assert resp.status_code == 200, resp.get_data(as_text=True)[:400]
    body = resp.get_json()
    assert body["screened"] is True
    assert body["verdict"] == "clean"


def test_post_to_kya_resource_url_serves(paid_client):
    resp = paid_client.post(
        "/x402/kya-trust-score", json={"agent_id": "front-door-probe"})
    assert resp.status_code == 200, resp.get_data(as_text=True)[:400]
    body = resp.get_json()
    assert body["resource"] == "kya-trust-score"
    assert "components" in body


def test_post_to_unknown_resource_is_404_not_405(paid_client):
    resp = paid_client.post("/x402/no-such-resource-xyz", json={})
    assert resp.status_code == 404
    assert resp.get_json()["error"] == "unknown_resource"


def test_discovery_402_names_the_working_paid_endpoint(paid_client):
    resp = paid_client.get("/x402/wallet-sanctions-screen")
    assert resp.status_code == 402
    body = resp.get_json()
    assert body["paid_endpoint"] == "/api/paid/wallet-sanctions-screen"
    # The advertised resource stays the canonical /x402/<id> URL.
    assert body["accepts"][0]["resource"] == "/x402/wallet-sanctions-screen"


def test_bound_challenge_402_names_the_working_paid_endpoint(paid_client):
    resp = paid_client.get(f"/x402/kya-trust-score?wallet={WALLET}")
    assert resp.status_code == 402
    body = resp.get_json()
    assert body["paid_endpoint"] == "/api/paid/kya-trust-score"
    assert body["challenge_id"]


# ---------------------------------------------------------------------------
# PKG-42-A: KYA is discoverable and quotable on the A2A surface
# ---------------------------------------------------------------------------

def test_agent_card_lists_kya_trust_score(a2a_client):
    resp = a2a_client.get("/.well-known/agent-card.json")
    assert resp.status_code == 200
    skills = resp.get_json()["skills"]
    ids = [s["id"] for s in skills]
    assert "kya-trust-score" in ids
    assert "wallet-sanctions-screen" in ids  # neighbour not displaced
    kya = next(s for s in skills if s["id"] == "kya-trust-score")
    # Scope honesty (trust law): the card says the score covers the
    # SINCOR registry, so a buyer learns the boundary before paying.
    assert "SINCOR" in kya["description"]


def test_a2a_quote_prices_kya_trust_score(a2a_client):
    from sincor2 import a2a_integration as ai

    kya = next(s for s in ai.SINCOR_SKILLS if s.id == "kya-trust-score")
    sanctions = next(
        s for s in ai.SINCOR_SKILLS if s.id == "wallet-sanctions-screen")
    # Same 3:1 ratio as the x402 rail ($0.015 KYA vs $0.005 sanctions).
    assert kya.axm_price_wei == 3 * sanctions.axm_price_wei

    resp = a2a_client.get("/api/a2a/quote?skill_id=kya-trust-score")
    assert resp.status_code == 200, resp.get_data(as_text=True)[:400]
    data = resp.get_json()
    assert data["skill_id"] == "kya-trust-score"
    assert data["axm_price_wei"] == str(kya.axm_price_wei)
    assert data["is_free"] is False  # a quote grants nothing


# ---------------------------------------------------------------------------
# PKG-43-A: /v1/a2a/pool is summary-by-default, full ledger on demand
# ---------------------------------------------------------------------------

def test_pool_default_is_summary_plus_first_page(market_client):
    resp = market_client.get("/v1/a2a/pool")
    assert resp.status_code == 200
    body = resp.get_json()
    # Scalars preserved verbatim.
    assert body["funded_axm"] == 1000.0
    assert body["allocated_axm"] == 25.0
    assert body["allocation_count"] == 25
    assert body["ledger_verification"]
    # Allocations paginated: first page of 20 out of 25.
    assert len(body["allocations"]) == 20
    assert body["allocations_total"] == 25
    assert body["allocations_page"] == 1
    assert body["allocations_per_page"] == 20
    assert body["allocations_pages"] == 2
    assert body["full_ledger_url"] == "/v1/a2a/pool?full=1"


def test_pool_pagination_params_are_honoured(market_client):
    resp = market_client.get("/v1/a2a/pool?per_page=5&page=2")
    assert resp.status_code == 200
    body = resp.get_json()
    assert len(body["allocations"]) == 5
    assert body["allocations_page"] == 2
    assert body["allocations_per_page"] == 5
    first_page = market_client.get("/v1/a2a/pool?per_page=5").get_json()
    assert (body["allocations"][0]["allocation_id"]
            != first_page["allocations"][0]["allocation_id"])


def test_pool_full_param_preserves_the_legacy_payload(market_client):
    resp = market_client.get("/v1/a2a/pool?full=1")
    assert resp.status_code == 200
    body = resp.get_json()
    assert len(body["allocations"]) == 25
    assert body["funded_axm"] == 1000.0
    assert body["ledger_verification"]
    # Legacy shape: no pagination dressing on the full payload.
    assert "allocations_total" not in body
    assert "full_ledger_url" not in body

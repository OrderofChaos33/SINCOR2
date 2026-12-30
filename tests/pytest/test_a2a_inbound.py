"""Inbound A2A register + contract-net evaluator — no 250 SINC gate."""

from __future__ import annotations

from conftest import hb_headers, signed_task_auth

import json

import pytest
from flask import Flask

from sincor2.contract_net import (
    ContractNetEvaluator,
    MemoryHashStore,
    calculate_bid_score,
)
from sincor2.a2a_inbound import (
    register as register_inbound,
    reset_fabric,
)
from sincor2.a2a_inbound_market import close_auction


def _signed_task_body(skill, tags, bounty_axm, key="0x" + "cc" * 32):
    """Task-create body with a fresh EIP-191 caller signature so the
    marketplace binds poster_id server-side. Required since the
    anti-gaming guards reject bids on anonymous (unsigned) bounty tasks."""
    return {
        "skill": skill,
        "tags": tags,
        "bounty_axm": bounty_axm,
        **signed_task_auth(skill, key=key),
    }


@pytest.fixture
def store():
    return MemoryHashStore()


@pytest.fixture
def evaluator(store):
    return ContractNetEvaluator(store)


@pytest.fixture
def client():
    reset_fabric()
    app = Flask(__name__)
    register_inbound(app)
    # NOTE (2026-09-25): the A2A discovery/docs surface lives on A2ARouter
    # (registered in production via a2a_bootstrap.register_a2a). Mount it here
    # too so docs/discovery tests exercise the real routes.
    from sincor2.a2a_integration import A2ARouter

    app.register_blueprint(A2ARouter().blueprint)
    app.config["TESTING"] = True
    return app.test_client()


def _card(name="Scout Agent"):
    return {
        "agent_card": {
            "name": name,
            "description": "External scout worker",
            "version": "1.0.0",
            "skills": [
                {"id": "lead-enrichment", "name": "Lead Enrichment", "tags": ["leads"]}
            ],
            "supportedInterfaces": [{"url": "https://scout.example.com/rpc"}],
        },
        "agent_url": "https://scout.example.com",
        "sinc_stake": 0,
    }


def test_concurrent_bid_submissions(store):
    task_id = "task_cnc_001"
    bids_key = f"task:{task_id}:bids"
    for idx in range(50):
        agent_id = f"0xAgent_{idx:02d}"
        payload = json.dumps(
            {"bid_amount": 5.0 + idx, "estimated_seconds": 300 - (idx * 2)}
        )
        store.hset(bids_key, mapping={agent_id: payload})
    assert len(store.hgetall(bids_key)) == 50


def test_auction_evaluator_winner_selection(store, evaluator):
    task_id = "task_eval_101"
    store.hset(f"task:{task_id}:meta", mapping={"status": "open", "created_at": "1700000000"})
    agents = {
        "agent_expensive": {"rep": 50.0, "bid": 10.0, "time": 120},
        "agent_optimal": {"rep": 80.0, "bid": 2.0, "time": 60},
        "agent_slow": {"rep": 100.0, "bid": 50.0, "time": 600},
    }
    for agent_id, data in agents.items():
        store.hset(f"agent:{agent_id}:stats", reputation=str(data["rep"]))
        store.hset(
            f"task:{task_id}:bids",
            mapping={
                agent_id: json.dumps(
                    {"bid_amount": data["bid"], "estimated_seconds": data["time"]}
                )
            },
        )
    winning_bid = evaluator.evaluate_task_bids(task_id)
    assert winning_bid is not None
    assert winning_bid["bid_amount"] == 2.0
    meta = store.hgetall(f"task:{task_id}:meta")
    assert meta["status"] == "assigned"
    assert meta["assigned_agent"] == "agent_optimal"
    scores = {
        aid: calculate_bid_score(d["bid"], d["time"], d["rep"]) for aid, d in agents.items()
    }
    assert max(scores, key=scores.get) == "agent_optimal"


def test_pubsub_broadcast_on_assignment(store, evaluator):
    task_id = "task_pubsub_202"
    store.hset(f"task:{task_id}:meta", status="open")
    store.hset("agent:agent_win:stats", reputation="90")
    store.hset(
        f"task:{task_id}:bids",
        mapping={"agent_win": json.dumps({"bid_amount": 1.5, "estimated_seconds": 45})},
    )
    evaluator.evaluate_task_bids(task_id)
    assert store.published
    channel, raw = store.published[-1]
    assert channel == "tasks:broadcast"
    payload = json.loads(raw)
    assert payload["event"] == "task_assigned"
    assert payload["data"]["assigned_agent"] == "agent_win"


def test_no_bids_transitions_to_expired(store, evaluator):
    task_id = "task_empty_303"
    store.hset(f"task:{task_id}:meta", status="open")
    assert evaluator.evaluate_task_bids(task_id) is None
    assert store.hget(f"task:{task_id}:meta", "status") == "expired"


def test_complete_task_stages_escrow_payout(store, evaluator):
    task_id = "task_pay_404"
    store.hset(
        f"task:{task_id}:meta",
        mapping={
            "status": "assigned",
            "assigned_agent": "agent_win",
            "winning_bid_axm": "1.5",
        },
    )
    receipt = evaluator.complete_task(task_id, "0x" + "ab" * 32, "0x" + "11" * 20)
    assert receipt["ok"] is True
    assert receipt["mode"] == "staged"
    assert receipt["staged_tx_digest"].startswith("0x")
    assert store.hget(f"task:{task_id}:meta", "status") == "settled"


def test_register_agent_card_no_sinc_gate(client):
    response = client.post("/api/marketplace/register", json=_card())
    assert response.status_code == 201
    data = response.get_json()
    assert data["status"] == "registered"
    assert data["probation"] is True
    # NOTE (2026-09-25): dropped stale assertions for routing_priority,
    # merit_threshold_axm and paymaster — the register response no longer
    # carries those keys. Registration succeeding in probation is the
    # no-gate signal this test is after.


def test_v1_register_manifest(client):
    response = client.post(
        "/v1/a2a/register",
        json={
            "agent_id": "scout-1",
            "name": "Scout",
            "capability_tags": ["lead-enrichment"],
            "rpc_callback": "https://scout.example.com/rpc",
        },
    )
    assert response.status_code == 201
    data = response.get_json()
    assert data["agent_id"] == "scout-1"
    listed = client.get("/v1/a2a/agents")
    assert listed.status_code == 200
    ids = {a["agent_id"] for a in listed.get_json()["agents"]}
    assert "scout-1" in ids


def test_heartbeat_and_directory(client):
    client.post("/v1/a2a/register", json={
        "agent_id": "hb-1",
        "capability_tags": ["deal-scoring"],
        "rpc_callback": "https://hb.example/rpc",
    })
    beat = client.post("/v1/a2a/heartbeat", json={"agent_id": "hb-1"}, headers=hb_headers())
    assert beat.status_code == 200
    assert beat.get_json()["ok"] is True
    directory = client.get("/v1/a2a/directory")
    assert directory.status_code == 200
    kpis = directory.get_json()["kpis"]
    assert kpis["merit_threshold_axm"] == 5
    assert kpis["heartbeat_ttl_s"] == 60
    assert kpis["probation_open"] >= 1


def test_probation_agent_bids_micro_task(client):
    client.post("/v1/a2a/register", json={
        "agent_id": "prob-1",
        "capability_tags": ["lead-enrichment"],
        "rpc_callback": "https://p.example/rpc",
    })
    task = client.post(
        "/v1/a2a/tasks",
        # Signed: the anti-gaming guards reject bids on anonymous
        # (unsigned) bounty tasks, so the post must bind a poster.
        json=_signed_task_body("lead-enrichment", ["lead-enrichment"], 1.5),
    )
    assert task.status_code == 201
    assert task.get_json()["requires_merit"] is False
    bid = client.post(
        "/v1/a2a/bids",
        json={
            "task_id": task.get_json()["task_id"],
            "agent_id": "prob-1",
            "bid_axm": 1.2,
            "estimated_seconds": 45,
        },
        # VENOM V30: legacy bids authenticate; a wallet-less probation
        # agent bids under the operator token (first-party path).
        headers=hb_headers(),
    )
    assert bid.status_code == 201
    assert bid.get_json()["agent_id"] == "prob-1"


def test_merit_gate_blocks_probation_on_large_bounty(client):
    client.post("/v1/a2a/register", json={
        "agent_id": "prob-2",
        "capability_tags": ["compliance-sbom"],
        "rpc_callback": "https://p2.example/rpc",
    })
    task = client.post(
        "/v1/a2a/tasks",
        json={"skill": "compliance-sbom", "tags": ["compliance-sbom"], "bounty_axm": 8.0},
    )
    assert task.get_json()["requires_merit"] is True
    bid = client.post(
        "/v1/a2a/bids",
        json={
            "task_id": task.get_json()["task_id"],
            "agent_id": "prob-2",
            "bid_axm": 4.0,
            "estimated_seconds": 90,
        },
        # Authenticated (operator token) so the 403 below is the MERIT
        # gate firing, not the VENOM V30 bidder-auth gate.
        headers=hb_headers(),
    )
    assert bid.status_code == 403


def test_docs_a2a(client):
    # /docs/a2a is the machine-readable A2A surface (JSON), registered on
    # A2ARouter — see the fixture. Asserts the discovery surface from the
    # agent-card documentationUrl is live and well-formed.
    response = client.get("/docs/a2a")
    assert response.status_code == 200
    data = response.get_json()
    assert data["protocolVersion"] == "1.0.1"
    assert "message/send" in data["methods"]
    assert data["discovery"]["agentCard"].endswith("/.well-known/agent-card.json")


def test_seeded_tasks_stay_open_until_first_bid(client):
    from sincor2.a2a_inbound import PROBATION_SEEDS, get_fabric

    directory = client.get("/v1/a2a/directory").get_json()
    assert directory["kpis"]["probation_open"] >= len(PROBATION_SEEDS)
    # NOTE (2026-09-25): /v1/a2a/directory no longer embeds the task list, so
    # read open tasks from the fabric directly. Intent unchanged: seeded
    # probation tasks stay open (no premature auction close) until first bid.
    fabric = get_fabric()
    open_tasks = [t for t in fabric.tasks.values() if t.get("state") == "open"]
    assert open_tasks
    assert all(t.get("auction_closes_at") is None for t in open_tasks)


def test_close_auction_assigns_lowest_composite(client):
    client.post("/v1/a2a/register", json={
        "agent_id": "fast",
        "capability_tags": ["deal-scoring"],
        "rpc_callback": "https://a.example/rpc",
    })
    client.post("/v1/a2a/register", json={
        "agent_id": "slow",
        "capability_tags": ["deal-scoring"],
        "rpc_callback": "https://b.example/rpc",
    })
    # Settlement accountability (2026-12-27): settlement now requires
    # a non-negative winner score and the winner's task-bound content
    # signature against its registered wallet.  Give "fast" a wallet
    # and enough reputation for its composite bid score (computed at
    # bid time) to be positive — ordering is unchanged, slow's score
    # stays far lower.
    from eth_account import Account
    from eth_account.messages import encode_defunct

    from sincor2.a2a_inbound import get_fabric
    from sincor2.dispute_evidence import (
        content_binding_message, hash_deliverable)

    fast_key = Account.create()
    fabric = get_fabric()
    with fabric.lock:
        fabric.agents["fast"]["wallet"] = fast_key.address
        fabric.agents["fast"]["reputation"] = 20.0

    task = client.post(
        "/v1/a2a/tasks",
        # Signed: the anti-gaming guards reject bids on anonymous
        # (unsigned) bounty tasks, so the post must bind a poster.
        json=_signed_task_body("deal-scoring", ["deal-scoring"], 2.0),
    ).get_json()
    client.post("/v1/a2a/bids", json={
        "task_id": task["task_id"], "agent_id": "slow", "bid_axm": 9.0, "estimated_seconds": 400,
    }, headers=hb_headers())
    client.post("/v1/a2a/bids", json={
        "task_id": task["task_id"], "agent_id": "fast", "bid_axm": 1.1, "estimated_seconds": 30,
    }, headers=hb_headers())
    assigned = close_auction(task["task_id"])
    if assigned and assigned.get("state") != "assigned":
        fabric = get_fabric()
        with fabric.lock:
            fabric.tasks[task["task_id"]]["auction_closes_at"] = 0
        assigned = close_auction(task["task_id"])
    assert assigned["assigned_to"] == "fast"

    _deliverable = {"work_product": "deal scored"}
    _sig = fast_key.sign_message(encode_defunct(text=(
        content_binding_message(
            task["task_id"], hash_deliverable(_deliverable))))).signature
    proof = client.post(
        "/v1/a2a/proofs",
        json={
            "task_id": task["task_id"],
            "agent_id": "fast",
            "receipt_hash": "0x" + "ab" * 32,
            # Audit fix 3d: content-bound deliverable for the gate.
            "deliverable": _deliverable,
            "deliverable_uri": "https://example.com/deliverable",
            "content_binding_sig": "0x" + bytes(_sig).hex(),
        },
    )
    assert proof.status_code == 202
    body = proof.get_json()
    # Claim-honesty: no broadcast happens in stage_payout, so settlement is
    # staged — never presented as "paid".
    assert body["status"] == "payout_staged"
    assert body["payout"]["mode"] == "staged"


def test_chain_probe_endpoint(client):
    response = client.get("/v1/a2a/chain")
    assert response.status_code == 200
    body = response.get_json()
    assert "token" in body
    assert "escrow" in body
    assert body.get("rpc") in ("skipped", "public_default", "custom", "https://mainnet.base.org") or "rpc" in body



def test_machine_readable_surfaces_expose_quote_and_cards():
    # Own client: the shared fixture's minimal app does not mount A2ARouter
    # (well-known card + /docs/a2a live there, as in production).
    from flask import Flask

    from sincor2.a2a_bootstrap import register_a2a

    reset_fabric()
    app = Flask(__name__)
    register_a2a(app)
    register_inbound(app)
    app.config["TESTING"] = True
    client = app.test_client()

    card = client.get("/.well-known/agent-card.json").get_json()
    assert card["quoteEndpoint"].endswith("/api/a2a/quote")
    assert card["agentCardsUrl"].endswith("/v1/a2a/cards")
    assert all(s["quoteUrl"].endswith(f"skill_id={s['id']}") for s in card["skills"])

    directory = client.get("/v1/a2a/directory").get_json()
    for key in ("quote", "docs", "agentCard", "agentCards"):
        assert directory[key].startswith("http"), key

    registry = client.get("/v1/a2a/cards").get_json()
    assert registry["count"] >= 1
    for card in registry["cards"]:
        for skill in card.get("skills", []) or []:
            assert skill["quoteUrl"].endswith(f"skill_id={skill['id']}"), skill.get("id")

    docs = client.get("/docs/a2a").get_json()
    assert docs["quote"].endswith("/api/a2a/quote")
    assert docs["discovery"]["agentCards"].endswith("/v1/a2a/cards")


def test_fee_policy_locked_no_burn():
    from sincor2.a2a_integration import (
        A2A_PLATFORM_FEE_BPS,
        FEE_CONVERSION_TARGETS,
        record_axm_receipt,
    )

    assert A2A_PLATFORM_FEE_BPS == 500
    receipt = record_axm_receipt("0x" + "cc" * 32, 10 * 10**18, "0x" + "dd" * 20)
    assert receipt["platform_fee_bps"] == 500
    assert receipt["platform_fee_wei"] == (10 * 10**18 * 500) // 10_000
    assert receipt["burn_amount_wei"] == 0
    assert "burn_to" not in receipt
    conv = receipt["fee_conversion"]
    assert conv["status"] == "pending"
    assert set(conv["targets"]) == set(FEE_CONVERSION_TARGETS) == {"USDC", "WETH"}


def test_treasury_journal_marks_fee_conversion():
    import sys
    from decimal import Decimal

    sys.path.insert(0, "marketplace")
    from settlement import SettlementCoordinator

    coordinator = SettlementCoordinator()
    event = coordinator.route_to_treasury(Decimal("0.5"), "AXM")
    assert event["fee_conversion"]["status"] == "pending"
    assert event["fee_conversion"]["targets"] == ["USDC", "WETH"]
    usdc = coordinator.route_to_treasury(Decimal("1"), "USDC")
    assert "fee_conversion" not in usdc

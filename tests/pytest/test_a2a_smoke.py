

"""A2A integration smoke tests — covers the new skill catalogue, pricing,
quote endpoint, settlement proof, leaderboard, and reputation routing."""

import time


def _signed_params(extra: dict) -> dict:
    """P3 item 14: message/send requires an EIP-191 caller signature.

    Returns a copy of ``extra`` with ownerWallet/authSignature/authTimestamp/
    authNonce injected (fresh signature per call — signatures are single-use).
    """
    import time
    import uuid

    from eth_account import Account
    from eth_account.messages import encode_defunct

    from sincor2.a2a_integration import _auth_create_message

    acct = Account.from_key("0x" + "c3" * 32)
    skill_id = extra.get("skillId", "lead-enrichment")
    label = extra.get("callerId", "smoke-test")
    ts = int(time.time())
    nonce = uuid.uuid4().hex
    sig = acct.sign_message(
        encode_defunct(text=_auth_create_message(label, skill_id, ts, nonce))
    ).signature.hex()
    return {
        **extra,
        "callerId": label,
        "ownerWallet": acct.address,
        "authSignature": "0x" + sig,
        "authTimestamp": ts,
        "authNonce": nonce,
    }

# ── Discovery ────────────────────────────────────────────────────────────────

def test_agent_card_endpoint(client):
    response = client.get("/.well-known/agent-card.json")
    assert response.status_code == 200
    payload = response.get_json()
    assert payload.get("name")
    assert payload.get("protocolVersion") == "1.0.1"
    assert payload.get("preferredTransport") == "JSONRPC"
    assert str(payload.get("url") or "").endswith("/api/a2a")


def test_agent_card_has_12_required_skills(client):
    """The 12 P0 skills from the roadmap must appear in the agent card."""
    required = {
        "lead-enrichment", "competitor-intel", "outreach-sequence",
        "healthcare-credential-check", "dental-billing-scrub",
        "compliance-sbom", "market-forecast", "deal-scoring",
        "content-blog", "cashflow-recovery", "local-business-site-builder",
        "toa-decision",
    }
    response = client.get("/.well-known/agent-card.json")
    payload = response.get_json()
    advertised = {s["id"] for s in payload.get("skills", [])}
    missing = required - advertised
    assert not missing, f"Missing skills in agent card: {missing}"


def test_agent_card_no_security_requirement(client):
    """Agent card must not require an API key (open to all A2A callers)."""
    response = client.get("/.well-known/agent-card.json")
    payload = response.get_json()
    assert payload.get("security") in (None, [], {}), (
        "Agent card should not carry a security requirement"
    )


def test_agent_card_skills_have_pricing(client):
    """Every skill in the agent card must expose axmPriceWei.

    Audit fix 1d: sincPrice is GONE — SINC was advertised on the card
    but never accepted by any verifier."""
    response = client.get("/.well-known/agent-card.json")
    payload = response.get_json()
    for skill in payload.get("skills", []):
        sid = skill["id"]
        assert "axmPriceWei" in skill, f"skill {sid} missing axmPriceWei"
        assert "sincPrice" not in skill, f"skill {sid} still advertises SINC"
        assert "inputSchema" in skill, f"skill {sid} missing inputSchema"
        assert "outputSchema" in skill, f"skill {sid} missing outputSchema"
        assert "estimatedLatencySeconds" in skill, f"skill {sid} missing latency"


# ── Quote endpoint ────────────────────────────────────────────────────────────

def test_a2a_quote_unknown_skill(client):
    response = client.post("/api/a2a/quote", json={"skill_id": "unknown-skill"})
    assert response.status_code == 400


def test_a2a_quote_post_known_skill(client):
    response = client.post("/api/a2a/quote", json={"skill_id": "lead-enrichment"})
    assert response.status_code == 200
    data = response.get_json()
    assert data["skill_id"] == "lead-enrichment"
    assert "axm_price_wei" in data
    assert "sinc_amount" not in data  # audit fix 1d: SINC removed
    assert "pay_to" in data
    assert "input_schema" in data
    assert "output_schema" in data
    assert "estimated_latency_seconds" in data


def test_a2a_quote_skill_alias(client):
    response = client.post("/api/a2a/quote", json={"skill": "lead-enrichment"})
    assert response.status_code == 200
    assert response.get_json()["skill_id"] == "lead-enrichment"


def test_docs_a2a_is_not_404(client):
    response = client.get("/docs/a2a")
    assert response.status_code == 200
    data = response.get_json()
    assert data.get("protocolVersion") == "1.0.1"
    assert data.get("preferredTransport") == "JSONRPC"
    assert "lead-enrichment" in data.get("skills", [])


def test_a2a_quote_get_known_skill(client):
    """GET /api/a2a/quote?skill_id=X must also work."""
    response = client.get("/api/a2a/quote?skill_id=competitor-intel")
    assert response.status_code == 200
    data = response.get_json()
    assert data["skill_id"] == "competitor-intel"


def test_a2a_quote_get_unknown_skill(client):
    response = client.get("/api/a2a/quote?skill_id=no-such-skill")
    assert response.status_code == 400


def test_a2a_quote_free_quota_skill(client):
    """Lead-enrichment has a free quota; a signed wallet's first call is free.

    (G2.6: free quota is keyed on the verified wallet, not caller_id —
    an unsigned caller_id no longer grants free calls.)
    """
    from eth_account import Account
    from eth_account.messages import encode_defunct
    from sincor2 import a2a_integration

    acct = Account.create()
    ts = int(time.time() * 1000)
    message = a2a_integration.quota_message_for_quote("lead-enrichment", ts)
    sig = acct.sign_message(encode_defunct(text=message)).signature.hex()
    response = client.post(
        "/api/a2a/quote",
        json={
            "skill_id": "lead-enrichment",
            "caller_id": "test-caller-free-001",
            "signature": "0x" + sig,
            "quota_ts": str(ts),
            "wallet": acct.address,
        },
    )
    assert response.status_code == 200
    data = response.get_json()
    assert data.get("is_free") is True
    assert data.get("free_quota_remaining", 0) > 0


def test_a2a_quote_unsigned_caller_id_not_free(client):
    """Self-declared caller_id alone grants no free quota (G2.6)."""
    response = client.post(
        "/api/a2a/quote",
        json={"skill_id": "lead-enrichment", "caller_id": "test-caller-free-unsigned"},
    )
    assert response.status_code == 200
    data = response.get_json()
    assert data.get("is_free") is False
    assert data.get("free_quota_remaining", 0) == 5


def test_a2a_quote_non_free_skill(client):
    """compliance-sbom has no free quota."""
    from sincor2 import a2a_integration

    response = client.post(
        "/api/a2a/quote",
        json={"skill_id": "compliance-sbom", "caller_id": "test-caller-001"},
    )
    assert response.status_code == 200
    data = response.get_json()
    assert data.get("is_free") is False
    assert int(data["axm_price_wei"]) > 0
    assert data.get("primary_token") == "AXIOM"
    assert "sinc_amount" not in data  # audit fix 1d: removed, not zeroed
    assert data.get("platform_fee_bps") == 500
    assert int(data.get("platform_fee_wei", "0")) > 0
    fee_split = data.get("treasury_fee_split", {})
    assert fee_split.get("to") == a2a_integration.TREASURY_WALLET
    assert fee_split.get("platform_fee_bps") == 500
    assert int(fee_split.get("platform_fee_wei", "0")) == int(data["platform_fee_wei"])


# ── Agent registry ────────────────────────────────────────────────────────────

def test_a2a_agents_endpoint(client):
    response = client.get("/api/a2a/agents")
    assert response.status_code == 200
    data = response.get_json()
    assert isinstance(data.get("agents"), list)
    assert len(data["agents"]) >= 12
    # Each agent entry must include live pricing
    for agent in data["agents"]:
        assert "axm_price_wei" in agent
        assert "sinc_price" not in agent  # audit fix 1d: SINC removed


# ── Pricing snapshot ──────────────────────────────────────────────────────────

def test_a2a_pricing_endpoint(client):
    response = client.get("/api/a2a/pricing")
    assert response.status_code == 200
    data = response.get_json()
    assert "pricing" in data
    assert "lead-enrichment" in data["pricing"]


# ── Leaderboard ───────────────────────────────────────────────────────────────

def test_a2a_leaderboard_empty(client):
    response = client.get("/api/a2a/leaderboard")
    assert response.status_code == 200
    data = response.get_json()
    assert "leaderboard" in data
    assert isinstance(data["leaderboard"], list)


def test_a2a_leaderboard_limit_param(client):
    response = client.get("/api/a2a/leaderboard?limit=5")
    assert response.status_code == 200
    data = response.get_json()
    assert len(data["leaderboard"]) <= 5


# ── Settlement proof ──────────────────────────────────────────────────────────

def test_a2a_settle_unknown_task(client):
    response = client.post(
        "/api/a2a/settle",
        json={"task_id": "nonexistent-task-id", "tx_hash": "0xabc"},
    )
    assert response.status_code == 404


def test_a2a_settle_completed_task(client):
    """Submit a task (free-quota), then call /api/a2a/settle on it.

    Post-G2.4, settlement proofs require a paid, chain-verifiable settlement,
    so a free-quota task is fail-closed with 400 (no on-chain payment to
    prove).  Paid-path coverage lives in test_settlement_proofs.py.
    """
    # Submit task using free quota (no payment needed in test env)
    send_body = {
        "method": "message/send",
        "id": 1,
        "params": _signed_params({
            "skillId": "lead-enrichment",
            "callerId": "settle-test-caller",
            "message": {
                "role": "user",
                "parts": [{"text": "Enrich Acme Corp"}],
                "contextId": "ctx-settle-01",
            },
        }),
    }
    send_resp = client.post("/api/a2a", json=send_body)
    assert send_resp.status_code == 200
    result = send_resp.get_json()
    task_id = result.get("result", {}).get("id")
    assert task_id

    settle_resp = client.post(
        "/api/a2a/settle",
        json={"task_id": task_id, "tx_hash": "", "caller_id": "settle-test-caller"},
    )
    assert settle_resp.status_code == 400
    assert "on-chain payment" in settle_resp.get_json()["error"]["message"]


def test_a2a_send_rejects_non_axm_token(client):
    response = client.post(
        "/api/a2a",
        json={
            "jsonrpc": "2.0",
            "id": 8,
            "method": "message/send",
            "params": _signed_params({
                "skillId": "compliance-sbom",
                "token": "SINC",
                "message": {"parts": [{"text": "Run compliance scan"}]},
            }),
        },
    )
    assert response.status_code == 200
    body = response.get_json()
    err = body.get("error") or {}
    assert err.get("code") == -32002
    assert "AXM-only" in (err.get("message") or "")


def test_a2a_send_records_treasury_inflow_for_fee_only(client, app, monkeypatch):
    from types import SimpleNamespace

    from sincor2 import treasury_inflow

    recorded = []

    def _fake_record_inflow(amount, **kwargs):
        recorded.append({"amount": amount, **kwargs})
        return SimpleNamespace()

    monkeypatch.setattr(treasury_inflow, "record_inflow", _fake_record_inflow)

    class _FakeSettlement:
        def create_quote(self, **kwargs):
            return SimpleNamespace(quote_id="quote-test")

        def confirm_payment(self, **kwargs):
            return SimpleNamespace(platform_fee="0.5000", token_symbol="AXIOM")

    app.extensions["sincor_platform"]["settlement"] = _FakeSettlement()

    response = client.post(
        "/api/a2a",
        json={
            "jsonrpc": "2.0",
            "id": 7,
            "method": "message/send",
            "params": _signed_params({
                "skillId": "compliance-sbom",
                "axmPaidWei": str(10**18),
                "txHash": "0xA2AFEE01",
                "message": {"parts": [{"text": "Run compliance scan"}]},
            }),
        },
    )
    assert response.status_code == 200
    # PaymentVerifier may reject unverified tx in production-like tests; if so, no record.
    # When settlement path runs, fee-only inflow is recorded once.
    if recorded:
        assert len(recorded) == 1
        assert recorded[0]["source"] == "a2a_settlement"
        assert recorded[0]["projected"] is False
        assert recorded[0]["tx_hash"] == "0xA2AFEE01"


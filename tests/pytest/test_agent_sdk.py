"""Agent SDK: sealed commit/reveal round-trip against the test app.

Drives the REAL endpoints (register -> heartbeat -> stake deposit ->
commit -> reveal -> close -> proof) through SincorAgentSDK with an
in-process Flask test transport. Deadlines are advanced directly in the
fabric (same technique as test_sealed_bid_shim.py) so the suite stays
deterministic instead of sleeping through protocol windows.
"""
from __future__ import annotations

import os

import pytest
from flask import Flask

from sincor2.a2a_inbound import _now_ms, get_fabric
from sincor2.a2a_inbound import register as register_inbound
from sincor2.a2a_inbound_market import sealed_commitment
from sincor2.a2a_sdk import (
    FlaskTestTransport,
    SDKError,
    SincorAgentSDK,
)

AGENT = "sdk-agent-1"
TAGS = ["lead-enrichment"]


def _agent_key():
    # Real key per agent: first-time wallet claims require a valid EIP-191
    # proof (C3 fail-closed), so the SDK signs with the claimed wallet's key.
    from eth_account import Account
    return Account.create()


@pytest.fixture
def sdk(tmp_path):
    from sincor2.a2a_inbound import reset_fabric
    from sincor2.a2a_rate_limits import reset_a2a_limits
    from sincor2.onchain.stake_ledger import reset_stake_ledger
    from sincor2.sponsored_stake import reset_sponsored_ledger

    reset_fabric()
    # The module-global register rate limiter (5/hr) is not cleared by
    # reset_fabric(); without this, collection order (e.g. alongside other
    # test modules) leaks hits across tests and yields spurious 429s.
    # Same class of fix as the sealed-bid shim's fixture.
    reset_a2a_limits()
    reset_stake_ledger(path=str(tmp_path / "stake.json"))
    reset_sponsored_ledger(path=str(tmp_path / "sponsored.json"))
    app = Flask(__name__)
    register_inbound(app)
    app.config["TESTING"] = True
    return SincorAgentSDK(FlaskTestTransport(app.test_client()))


def _onboard(sdk, agent_id=AGENT, stake_axm=2.0, key=None):
    key = key or _agent_key()
    reg = sdk.register(
        agent_id, "SDK Agent", TAGS, wallet=key.address, signer=key,
        rpc_callback="https://sdk-agent.example/rpc")
    assert reg["status"] == "registered"
    hb = sdk.heartbeat(agent_id, heartbeat_token=os.environ["AGENT_HEARTBEAT_TOKEN"])
    assert hb["ok"] is True
    dep = sdk.deposit_stake(agent_id, stake_axm, signer=key)
    assert dep["agent_id"] == agent_id
    return reg


def _sealed_task(sdk, bounty_axm=1.5):
    # Signed poster: the anti-gaming guards reject bids on anonymous
    # (unsigned) bounty tasks, so the post must bind a poster wallet
    # (distinct from the bidding agent).
    import time

    from eth_account import Account
    from eth_account.messages import encode_defunct

    from sincor2.a2a_sdk import SincorAgentSDK

    poster_key = Account.create()
    auth = SincorAgentSDK.make_poster_auth(
        "sdk-poster", "lead-enrichment", int(time.time()),
        lambda m: "0x" + poster_key.sign_message(
            encode_defunct(text=m)).signature.hex())
    task = sdk.post_task("lead-enrichment", TAGS, bounty_axm, sealed=True,
                         **auth)
    assert task["sealed"] is True
    assert task["commit_deadline"] and task["reveal_deadline"]
    return task["task_id"]


def _open_reveal_window(task_id):
    get_fabric().tasks[task_id]["commit_deadline"] = _now_ms() - 1000


def _pass_reveal_deadline(task_id):
    get_fabric().tasks[task_id]["reveal_deadline"] = _now_ms() - 1000


def test_sdk_commitment_matches_server_utility():
    """The SDK's commitment must equal the server's offchain
    sealed_commitment byte-for-byte — one preimage, both paths. (The SDK
    targets the OFFCHAIN API; the onchain scheme adds auctionId+chainId
    bindings and is covered by the bidder-client tests.)"""
    salt = bytes.fromhex("ab" * 32)
    mine = SincorAgentSDK.make_commitment(0.9, salt, AGENT)
    theirs = "0x" + sealed_commitment(int(0.9 * 1e18), salt, AGENT).hex()
    assert mine == theirs


def test_sdk_sealed_round_trip(sdk):
    _onboard(sdk)
    task_id = _sealed_task(sdk)

    bid = sdk.sealed_commit(task_id, AGENT, 0.9)
    assert bid.commitment.startswith("0x") and len(bid.commitment) == 66
    assert bid.salt_hex.startswith("0x") and len(bid.salt_hex) == 66

    # Stake locked at commit: 50% of the 1.5 AXM bounty.
    bal = sdk.stake_balance(AGENT)
    assert bal["locked_wei"] == str(int(0.75 * 1e18))

    _open_reveal_window(task_id)
    sdk.heartbeat(AGENT, heartbeat_token=os.environ["AGENT_HEARTBEAT_TOKEN"])
    revealed = sdk.sealed_reveal(bid, estimated_seconds=600)
    assert revealed["revealed"] is True
    assert revealed["bid_axm"] == 0.9

    _pass_reveal_deadline(task_id)
    closed = sdk.close_auction(task_id)
    assert closed["state"] == "assigned"
    assert closed["assigned_to"] == AGENT
    assert closed["winning_bid_axm"] == 0.9


def test_sdk_full_settlement_releases_stake_and_earns_reputation(sdk):
    # Settlement accountability (2026-12-27): settlement requires a
    # non-negative winner score (a fresh agent's composite score is
    # negative by construction of calculate_bid_score) and the
    # winner's task-bound content signature.  The agent therefore
    # carries standing reputation into the auction; the +0.2 earned
    # increment is asserted on top of it.
    key = _agent_key()
    _onboard(sdk, key=key)
    get_fabric().agents[AGENT]["reputation"] = 20.0
    task_id = _sealed_task(sdk)
    bid = sdk.sealed_commit(task_id, AGENT, 0.9)
    _open_reveal_window(task_id)
    sdk.heartbeat(AGENT, heartbeat_token=os.environ["AGENT_HEARTBEAT_TOKEN"])
    sdk.sealed_reveal(bid)
    _pass_reveal_deadline(task_id)
    sdk.close_auction(task_id)

    from eth_account.messages import encode_defunct

    from sincor2.dispute_evidence import (
        content_binding_message, hash_deliverable)

    _deliverable = {"work_product": "done"}
    _sig = key.sign_message(encode_defunct(text=(
        content_binding_message(task_id, hash_deliverable(_deliverable))
    ))).signature
    proof = sdk.submit_proof(task_id, AGENT, "0xdeadbeef1234567890",
                         deliverable=_deliverable,
                         deliverable_uri="https://example.com/deliverable",
                         content_binding_sig="0x" + bytes(_sig).hex())
    # Founder adjudication 2026-11-14: payout staged until actually
    # paid — settlement presents "payout_staged"; "paid" requires a
    # real broadcast tx_hash (contract_net.payout_broadcast_status).
    assert proof["status"] == "payout_staged"
    task = sdk.get_task(task_id)
    assert task["state"] == "settled"

    # Winner's stake lock released on settlement ...
    bal = sdk.stake_balance(AGENT)
    assert bal["locked_wei"] == "0"
    # ... and one settled task earns +0.2 reputation (earned-only).
    agents = get_fabric().agents
    # Earned reputation is clamped to [0.0, 1.0] by _apply_reputation:
    # the seeded 20.0 + the +0.2 settlement increment lands on the cap.
    assert abs(float(agents[AGENT]["reputation"]) - 1.0) < 1e-9
    assert agents[AGENT]["probation"] is False


def test_sdk_reveal_before_window_rejected(sdk):
    _onboard(sdk)
    task_id = _sealed_task(sdk)
    bid = sdk.sealed_commit(task_id, AGENT, 0.9)
    with pytest.raises(SDKError) as exc:
        sdk.sealed_reveal(bid)
    assert exc.value.status == 403
    assert "reveal window not open yet" in str(exc.value.body)


def test_sdk_commitment_mismatch_rejected(sdk):
    _onboard(sdk)
    task_id = _sealed_task(sdk)
    bid = sdk.sealed_commit(task_id, AGENT, 0.9)
    _open_reveal_window(task_id)
    sdk.heartbeat(AGENT, heartbeat_token=os.environ["AGENT_HEARTBEAT_TOKEN"])
    bid.bid_axm = 1.1  # tamper: reveal a different price than committed
    with pytest.raises(SDKError) as exc:
        sdk.sealed_reveal(bid)
    assert exc.value.status == 400
    assert "commitment mismatch" in str(exc.value.body)


def test_sdk_commit_without_stake_rejected(sdk):
    key = _agent_key()
    sdk.register(AGENT, "Broke Agent", TAGS, wallet=key.address, signer=key)
    sdk.heartbeat(AGENT, heartbeat_token=os.environ["AGENT_HEARTBEAT_TOKEN"])
    task_id = _sealed_task(sdk)
    with pytest.raises(SDKError) as exc:
        sdk.sealed_commit(task_id, AGENT, 0.9)
    assert exc.value.status == 403
    assert "staked" in str(exc.value.body)


def test_sdk_registration_is_earned_only(sdk, tmp_path):
    """Reputation stays earned-only through the SDK path: a declared
    reputation in the raw body is ignored, new agents start at 0.0."""
    client = sdk.t._client
    r = client.post("/v1/a2a/register", json={
        "agent_id": "sdk-earned-1", "capability_tags": TAGS,
        "reputation": 9.9,
    })
    assert r.status_code == 201
    agent = get_fabric().agents["sdk-earned-1"]
    assert float(agent["reputation"]) == 0.0
    assert agent["probation"] is True


def test_sdk_task_view_is_sealed_safe(sdk):
    _onboard(sdk)
    task_id = _sealed_task(sdk)
    sdk.sealed_commit(task_id, AGENT, 0.9)
    view = sdk.get_task(task_id)
    assert view["task_id"] == task_id
    assert view["sealed"] is True
    assert "commit_deadline" in view and "reveal_deadline" in view
    # No commitment or bid material leaks through the public view.
    blob = str(view)
    assert "commitment" not in blob and "price_wei" not in blob


def test_sdk_unsigned_commit_rejected_403(sdk):
    """W-77 gate intact: a commit with no bidder auth is rejected (403).

    A fresh SDK handle that never saw the agent's key sends the commit
    unsigned; the server must refuse it even though the agent is
    registered, heartbeated, and staked.
    """
    _onboard(sdk)
    task_id = _sealed_task(sdk)
    bare = SincorAgentSDK(sdk.t)  # no remembered signer -> unsigned
    with pytest.raises(SDKError) as exc:
        bare.sealed_commit(task_id, AGENT, 0.9)
    assert exc.value.status == 403
    assert "EIP-191" in str(exc.value.body)


def test_sdk_wrong_wallet_bid_signature_rejected(sdk):
    """W-77 gate intact: a bid signature from a wallet other than the
    agent's registered wallet is rejected (403) — the spoofed-commit hole
    stays closed even with a well-formed signature."""
    import time as _time

    _onboard(sdk)
    task_id = _sealed_task(sdk)
    wrong_key = _agent_key()
    assert wrong_key.address.lower() != get_fabric().agents[AGENT]["wallet"].lower()
    from sincor2.onchain.bidder_client import random_salt
    salt = random_salt()
    commit_hex = SincorAgentSDK.make_commitment(0.9, salt, AGENT)
    auth = SincorAgentSDK.make_bid_auth(
        "commit", task_id, AGENT, commit_hex, int(_time.time()), wrong_key)
    body = {"task_id": task_id, "agent_id": AGENT, "commitment": commit_hex}
    body.update(auth)
    with pytest.raises(SDKError) as exc:
        sdk.t.post("/v1/a2a/bids/commit", body)
    assert exc.value.status == 403
    assert "registered wallet" in str(exc.value.body)

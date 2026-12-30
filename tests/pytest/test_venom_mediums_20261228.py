"""VENOM self-review 2026-12-28 — regression tests for the four
CONFIRMED Medium findings (report:
~/workspace/org/VENOM-SINCOR-STACK-2026-12-28.md).

* V1 — ``_release_sybil_hold`` staged payouts with none of the PR #905
  accountability gates: an agent sanctioned AFTER its payout was held
  was paid on release. The release now re-runs the gate (sanctioned
  winner/poster, agent-class mandate, negative score/reputation,
  mandatory task-bound content-binding signature).
* V30 — legacy ``POST /v1/a2a/bids`` accepted unauthenticated bids in
  any registered agent's name (only its public agent_id was needed).
  The route now requires the W-77 bidder auth (registered-wallet
  EIP-191 signature, purpose "place", or the operator token).
* V15 / W-269 — the synthetic-market kill switch was dead code on
  ``POST /v1/a2a/tasks``: the route passed the server-bound poster WALLET
  (or None) to a check that prefix-matches AGENT IDS. The route now
  also checks the body's agent_id, like its sibling routes.

(V12, the JWT token-type fix, is covered by the ported
test_admin_identity_token_type.py from branch xioix/admin-identity-fix.)

Isolation mirrors test_settlement_accountability.py / test_sybil_ring_w81.py.
"""
from __future__ import annotations

import os
import shutil
import tempfile

import pytest
from eth_account import Account
from eth_account.messages import encode_defunct
from flask import Flask

from conftest import hb_headers, signed_task_auth

from sincor2 import agent_sanctions as sanctions
from sincor2 import kya_registry as kya
from sincor2.a2a_inbound import _now_ms, get_fabric, register as register_inbound, reset_fabric
from sincor2.a2a_inbound_market import _release_sybil_hold
from sincor2.dispute_evidence import content_binding_message, hash_deliverable

from bid_testkit import bid_auth_fields, register_wallet_agent


@pytest.fixture(autouse=True)
def _isolated_state(monkeypatch, tmp_path):
    kya_dir = tempfile.mkdtemp(prefix="venom_med_kya_")
    store_fd, store_path = tempfile.mkstemp(
        prefix="venom_med_kya_", suffix=".json")
    os.close(store_fd)
    if os.path.exists(store_path):
        os.unlink(store_path)
    monkeypatch.setenv("KYA_STORE_PATH", store_path)
    monkeypatch.setenv("SINCOR_DATA_DIR", kya_dir)
    monkeypatch.setenv(
        "SINCOR_PROOF_VERIFICATION_DB_PATH",
        str(tmp_path / "proof_verifications.db"))
    monkeypatch.setenv(
        "SINCOR_AGENT_SANCTIONS_PATH", str(tmp_path / "sanctions.json"))
    monkeypatch.setenv(
        "SINCOR_SETTLEMENT_AUDIT_PATH", str(tmp_path / "audit_queue.json"))
    kya.reset()
    reset_fabric()
    sanctions.reset_sanctions()
    yield
    kya.reset()
    reset_fabric()
    sanctions.reset_sanctions()
    if os.path.exists(store_path):
        os.unlink(store_path)
    shutil.rmtree(kya_dir, ignore_errors=True)


@pytest.fixture
def client():
    reset_fabric()
    app = Flask(__name__)
    register_inbound(app)
    app.config["TESTING"] = True
    return app.test_client()


# ---------------------------------------------------------------------------
# V1 — hold release must re-run the settlement accountability gate
# ---------------------------------------------------------------------------

def _held_task(task_id="task-v1-hold", winner="v1-worker",
               poster="v1-poster", wallet="0x1111111111111111111111111111111111111111",
               evidence=None, reputation=1.0):
    """Manufacture a held payout directly in the fabric (the shape
    _hold_payout_for_review leaves behind), proof record included."""
    fabric = get_fabric()
    fabric.agents[winner] = {
        "agent_id": winner, "name": winner, "wallet": wallet,
        "reputation": reputation,
    }
    fabric.agents[poster] = {
        "agent_id": poster, "name": poster,
        "wallet": "0x2222222222222222222222222222222222222222",
        "reputation": 1.0,
    }
    fabric.tasks[task_id] = {
        "task_id": task_id, "state": "held", "assigned_to": winner,
        "poster_id": poster, "winning_bid_axm": 2.5, "bounty_axm": 2.5,
        "tags": ["lead-enrichment"], "proof_id": "prf_v1",
        "sybil_hold": {
            "task_id": task_id, "agent_id": winner, "wallet": wallet,
            "amount_axm": 2.5, "receipt_hash": "0x" + "ab" * 32,
            "proof_id": "prf_v1", "kind": "sybil_review",
            "reason": "venom v1 regression hold", "ring": {},
            "held_at": _now_ms(), "evidence": evidence, "tags": [],
            "status": "held",
        },
    }
    fabric.proofs["prf_v1"] = {
        "proof_id": "prf_v1", "task_id": task_id, "agent_id": winner,
        "status": "held",
    }
    return task_id


def test_v1_release_refused_when_winner_sanctioned_after_hold():
    """The report's PoC: sanction lands AFTER the hold; the release
    must refuse and stage nothing."""
    task_id = _held_task()
    sanctions.sanction_agent(
        "v1-worker", reason="venom v1 regression: sanctioned after hold",
        order_ref="venom-2026-12-28")
    assert sanctions.is_sanctioned("v1-worker")

    with pytest.raises(PermissionError, match="sanctioned"):
        _release_sybil_hold(task_id, decided_by="test-admin")

    task = get_fabric().tasks[task_id]
    assert task["state"] == "held"          # hold untouched
    assert "payout_axm" not in task          # nothing staged/settled
    assert task.get("sybil_hold") is not None


def test_v1_release_refused_when_poster_sanctioned_after_hold():
    task_id = _held_task()
    sanctions.sanction_agent(
        "v1-poster", reason="venom v1 regression: poster sanctioned",
        order_ref="venom-2026-12-28")
    with pytest.raises(PermissionError, match="poster.*sanctioned"):
        _release_sybil_hold(task_id, decided_by="test-admin")
    assert get_fabric().tasks[task_id]["state"] == "held"


def test_v1_release_refused_when_winner_reputation_went_negative():
    task_id = _held_task()
    get_fabric().agents["v1-worker"]["reputation"] = -0.5
    with pytest.raises(PermissionError, match="reputation is negative"):
        _release_sybil_hold(task_id, decided_by="test-admin")
    assert get_fabric().tasks[task_id]["state"] == "held"


def test_v1_release_refused_when_bound_evidence_lacks_signature():
    """A hold carrying content-bound evidence with NO content-binding
    signature fails the mandatory task-bound check at release, exactly
    as submit_proof would refuse it."""
    key = Account.create()
    deliverable = {"work_product": "v1 deliverable"}
    evidence = {
        "payment_receipt_hash": "0x" + "cd" * 32,
        "deliverable_hash": hash_deliverable(deliverable),
        "deliverable_uri": "https://example.com/deliverable",
        "content_binding_sig": "",
    }
    task_id = _held_task(wallet=key.address, evidence=evidence)
    with pytest.raises(PermissionError, match="content_binding_sig"):
        _release_sybil_hold(task_id, decided_by="test-admin")
    assert get_fabric().tasks[task_id]["state"] == "held"


def test_v1_release_with_valid_task_bound_signature_settles():
    """Control: bound evidence carrying a valid task-bound signature
    by the winner's registered wallet releases and settles."""
    key = Account.create()
    task_id = "task-v1-signed"
    deliverable = {"work_product": "v1 deliverable"}
    dhash = hash_deliverable(deliverable)
    sig = key.sign_message(
        encode_defunct(text=content_binding_message(task_id, dhash))
    ).signature
    evidence = {
        "payment_receipt_hash": "0x" + "cd" * 32,
        "deliverable_hash": dhash,
        "deliverable_uri": "https://example.com/deliverable",
        "content_binding_sig": "0x" + bytes(sig).hex(),
    }
    _held_task(task_id=task_id, wallet=key.address, evidence=evidence)
    snap = _release_sybil_hold(task_id, decided_by="test-admin")
    assert snap["payout"]["ok"] is True
    assert get_fabric().tasks[task_id]["state"] == "settled"


def test_v1_clean_hold_still_releases():
    """Control: an unsanctioned winner on an evidence-free hold
    releases exactly as before the gate existed."""
    task_id = _held_task()
    snap = _release_sybil_hold(task_id, decided_by="test-admin")
    assert snap["payout"]["ok"] is True
    task = get_fabric().tasks[task_id]
    assert task["state"] == "settled"
    assert task["payout_axm"] == 2.5


# ---------------------------------------------------------------------------
# V30 — legacy plaintext bids require W-77 bidder authentication
# ---------------------------------------------------------------------------

def _open_task(client, skill="lead-enrichment"):
    body = {"skill": skill, "tags": [skill], "bounty_axm": 1.5}
    body.update(signed_task_auth(skill))
    r = client.post("/v1/a2a/tasks", json=body)
    assert r.status_code == 201, r.get_json()
    return r.get_json()["task_id"]


def test_v30_unsigned_bid_in_another_agents_name_refused(client):
    """The report's PoC: a bare POST naming a registered, wallet-
    verified victim — no signature, no token — must be refused and
    must store nothing."""
    register_wallet_agent(client, "victim-1")
    task_id = _open_task(client)

    r = client.post("/v1/a2a/bids", json={
        "task_id": task_id, "agent_id": "victim-1",
        "bid_axm": 1.2, "estimated_seconds": 45,
    })
    assert r.status_code == 403, r.get_json()
    fabric = get_fabric()
    assert not [b for b in fabric.bids.values()
                if b.get("agent_id") == "victim-1"]


def test_v30_signed_legacy_bid_accepted(client):
    """Control: the victim itself signs the legacy bid (purpose
    "place", payload binds bid terms) and the bid lands."""
    key = register_wallet_agent(client, "victim-2")
    task_id = _open_task(client)

    body = {"task_id": task_id, "agent_id": "victim-2",
            "bid_axm": 1.2, "estimated_seconds": 45}
    body.update(bid_auth_fields(key, "place", task_id, "victim-2", "1.2:45"))
    r = client.post("/v1/a2a/bids", json=body)
    assert r.status_code == 201, r.get_json()
    assert r.get_json()["agent_id"] == "victim-2"


def test_v30_operator_token_legacy_bid_accepted(client):
    """Control: first-party callers authenticate with the operator
    heartbeat token (the _require_bid_auth fast path), including for
    wallet-less agents."""
    client.post("/v1/a2a/register", json={
        "agent_id": "ops-agent",
        "capability_tags": ["lead-enrichment"],
        "rpc_callback": "https://ops.example/rpc",
    })
    task_id = _open_task(client)
    r = client.post("/v1/a2a/bids", json={
        "task_id": task_id, "agent_id": "ops-agent",
        "bid_axm": 1.1, "estimated_seconds": 60,
    }, headers=hb_headers())
    assert r.status_code == 201, r.get_json()


def test_v30_wrong_wallet_signature_refused(client):
    """A signature from a DIFFERENT wallet than the agent's registered
    one does not authorize a bid in that agent's name."""
    register_wallet_agent(client, "victim-3")
    attacker_key = Account.create()
    task_id = _open_task(client)

    body = {"task_id": task_id, "agent_id": "victim-3",
            "bid_axm": 1.2, "estimated_seconds": 45}
    body.update(bid_auth_fields(
        attacker_key, "place", task_id, "victim-3", "1.2:45"))
    r = client.post("/v1/a2a/bids", json=body)
    assert r.status_code == 403, r.get_json()


# ---------------------------------------------------------------------------
# V15 / W-269 — the synthetic-market kill switch must fire on task posts
# ---------------------------------------------------------------------------

def test_v15_kill_switch_blocks_synthetic_task_post(client, monkeypatch):
    """The report's PoC: with SINCOR_SYNTHETIC_MARKET_OFF=1, an
    unsigned task post naming sincor-fountain-1 was created (201).
    It must now be refused (403), as bids already were."""
    monkeypatch.setenv("SINCOR_SYNTHETIC_MARKET_OFF", "1")
    before = set(get_fabric().tasks)  # fabric carries standing seed listings
    r = client.post("/v1/a2a/tasks", json={
        "skill": "lead-enrichment", "tags": ["lead-enrichment"],
        "bounty_axm": 1.5, "agent_id": "sincor-fountain-1",
    })
    assert r.status_code == 403, r.get_json()
    assert set(get_fabric().tasks) == before  # nothing was created


def test_v15_kill_switch_allows_ordinary_task_post(client, monkeypatch):
    """Control: the switch blocks only synthetic participants —
    an ordinary poster is unaffected while it is on."""
    monkeypatch.setenv("SINCOR_SYNTHETIC_MARKET_OFF", "1")
    r = client.post("/v1/a2a/tasks", json={
        "skill": "lead-enrichment", "tags": ["lead-enrichment"],
        "bounty_axm": 1.5, "agent_id": "external-poster-1",
    })
    assert r.status_code == 201, r.get_json()


def test_v15_synthetic_task_post_allowed_when_switch_off(client):
    """Control: with the switch off (default), behavior is unchanged."""
    r = client.post("/v1/a2a/tasks", json={
        "skill": "lead-enrichment", "tags": ["lead-enrichment"],
        "bounty_axm": 1.5, "agent_id": "sincor-fountain-1",
    })
    assert r.status_code == 201, r.get_json()

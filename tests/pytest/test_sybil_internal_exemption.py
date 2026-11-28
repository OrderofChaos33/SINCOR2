"""Internal-origin exemption from the tombstone payout block.

Production failure (2026-11-25): the marketplace settlement count
froze at 273.  The liveness loop's reveal misses during the stall
era ghosted the platform's own market-maker cohort, and the ghost
penalty tombstones the ghosting agent's wallet PERMANENTLY (KYA
tombstones are append-mostly history — no expiry, no removal path).
``sybil_defense.quarantine_check`` then blocks the payout whenever
ANY cluster member is tombstoned — for a singleton cluster that is
the payee itself — so ``submit_proof`` raised PermissionError (HTTP
403 "payout quarantined: cluster member(s) tombstoned:
sincor-liveness-02") on every cohort win.  Live probe of
GET /v1/kya/tombstones on 2026-11-25 showed ALL SIX cohort agents
(sincor-liveness-01..06) tombstoned for ghosting: the entire engine
fleet was exiled from ever being paid, by penalties earned from the
platform loop's own reveal-window misses.

The tombstone layer exists to stop EXTERNAL rebirth whitewashing:
a killed wallet backing a fresh identity.  Internal identities are
platform-minted and server-stamped at registration (origin spoofing
stays external), and the ring layer already exempts them
(``_burst_cohort`` returns [] for internal candidates) — as does the
pool-backing gate (``poster_pool_eligible``).  The wallet-cluster
tombstone layer was the one layer that did not.

The fix: in ``quarantine_check``, when the payee's origin is
"internal", a tombstoned cluster member FLAGS the payout for audit
instead of quarantining it.  Nothing else changes:

* external payees stay blocked exactly as before (control test);
* the >= 3 shared-wallet cluster block still fires for EVERY
  origin, internal included — a shared wallet at that size is
  sybil-shaped no matter who minted the identities;
* the tombstone itself is still written and still reported in the
  verdict (``tombstoned_members``) — audit visibility is kept, and
  the ghost's economic penalty (reputation reset to 0.0) stands;
* the registration whitewash gate is untouched: a tombstoned
  wallet still cannot back a NEW identity, internal or not.

No Flask server, no chain.  KYA + fabric persistence are redirected
to temp dirs and both registries are reset per test (mirrors
test_sybil_fix.py).
"""
from __future__ import annotations

import os
import shutil
import tempfile

import pytest
from eth_account import Account
from eth_account.messages import encode_defunct

from sincor2 import kya_registry as kya
from sincor2.a2a_inbound import _now_ms, get_fabric, reset_fabric
from sincor2.a2a_identity import register_message as _new_registration_message
from sincor2.a2a_inbound_ext import register_agent_record
from sincor2.a2a_inbound_market import submit_proof
from sincor2.sybil_defense import quarantine_check


@pytest.fixture(autouse=True)
def _isolated_state(monkeypatch):
    """Hermetic KYA + fabric state per test (mirrors test_sybil_fix)."""
    kya_dir = tempfile.mkdtemp(prefix="sybil_kya_")
    store_fd, store_path = tempfile.mkstemp(prefix="sybil_kya_",
                                            suffix=".json")
    os.close(store_fd)
    if os.path.exists(store_path):
        os.unlink(store_path)
    monkeypatch.setenv("KYA_STORE_PATH", store_path)
    monkeypatch.setenv("SINCOR_DATA_DIR", kya_dir)
    kya.reset()
    reset_fabric()
    yield
    kya.reset()
    reset_fabric()
    if os.path.exists(store_path):
        os.unlink(store_path)
    shutil.rmtree(kya_dir, ignore_errors=True)


def _register(agent_id: str, key, origin: str = ""):
    """Register with a valid EIP-191 proof; optionally stamp origin.

    Engine-minted identities are origin-stamped "internal" by the
    server at registration; tests set the stamp directly on the
    fabric record, as test_sybil_ring_w81.py does.
    """
    body = {
        "agent_id": agent_id,
        "name": agent_id,
        "description": "internal exemption probe agent",
        "version": "0.1.0",
        "capability_tags": ["lead-enrichment"],
        "skills": [{"id": "lead-enrichment", "name": "Lead Enrichment"}],
        "rpc_callback": "https://probe.example/rpc",
        "wallet": key.address,
        "chain_id": 8453,
    }
    ts = _now_ms()
    message = _new_registration_message(agent_id, ts)
    sig = key.sign_message(encode_defunct(text=message)).signature
    body["registration_wallet"] = key.address
    body["registration_ts"] = ts
    body["registration_signature"] = "0x" + bytes(sig).hex()
    record = register_agent_record(body)
    if origin:
        get_fabric().agents[agent_id]["origin"] = origin
    return record


def _assigned_task(task_id: str, agent_id: str, assigned_ago_ms: int):
    fabric = get_fabric()
    fabric.tasks[task_id] = {
        "task_id": task_id,
        "state": "assigned",
        "assigned_to": agent_id,
        "assigned_at": _now_ms() - assigned_ago_ms,
        "time_est_ms": 60_000,
        "tags": ["lead-enrichment"],
        "poster_id": "poster-1",
        "winning_bid_axm": 1.0,
        "bounty_axm": 1.0,
    }
    return task_id


def test_internal_tombstoned_payee_is_flagged_not_quarantined():
    """The production shape: an internal engine agent ghosted once
    (loop-side reveal miss), its wallet is tombstoned, and it then
    wins a task.  The payout must FLAG for audit, not block."""
    key = Account.create()
    _register("engine-1", key, origin="internal")
    kya.flag_ghost("engine-1")
    assert kya.is_wallet_tombstoned(key.address)

    verdict = quarantine_check("engine-1")
    assert verdict["tombstoned_members"] == ["engine-1"]  # still reported
    assert verdict["quarantined"] is False
    assert verdict["flagged"] is True  # audit-visible instead of blocked


def test_external_tombstoned_payee_stays_quarantined():
    """Control: the exemption is origin-scoped.  An external agent
    behind a tombstoned wallet is blocked exactly as before."""
    key = Account.create()
    _register("ext-1", key)
    kya.flag_ghost("ext-1")
    assert kya.is_wallet_tombstoned(key.address)

    verdict = quarantine_check("ext-1")
    assert verdict["tombstoned_members"] == ["ext-1"]
    assert verdict["quarantined"] is True


def test_internal_cluster_of_three_still_quarantined():
    """The >= 3 shared-wallet block is NOT exempted: three internal
    identities on one wallet remain sybil-shaped and blocked."""
    key = Account.create()
    for aid in ("engine-a", "engine-b", "engine-c"):
        _register(aid, key, origin="internal")

    verdict = quarantine_check("engine-a")
    assert verdict["cluster_size"] == 3
    assert verdict["quarantined"] is True


def test_internal_tombstoned_payee_proof_settles():
    """End-to-end production regression: submit_proof for a
    tombstoned internal winner must not raise PermissionError."""
    key = Account.create()
    _register("engine-2", key, origin="internal")
    kya.flag_ghost("engine-2")

    _assigned_task("task-engine-1", "engine-2", assigned_ago_ms=1_000)
    result = submit_proof("task-engine-1", "engine-2", "0x" + "ab" * 16)
    assert result is not None

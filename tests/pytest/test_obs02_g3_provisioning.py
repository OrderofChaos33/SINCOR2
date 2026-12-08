"""OBS-02 gap G3 tests: the provisioning actor.

Contract under test (OBS-02-DEPLOYMENT-DEFINITION.md Part 1 lifecycle
events + OBS-02-METERING-SPEC.md section 5, gap G3):

* ``provision_deployment`` opens/creates the chain with capture ON
  (explicitly, regardless of the global ``SINCOR_AUDIT_TRAIL_ENABLED``
  flag) and writes ``deployment.registered`` as the chain's first entry
  (seq 0 on a fresh chain), authored by ``sincor-provisioning`` and
  stamped with the ``deployment_id`` (gap G1). Its detail carries at
  least the ``customer_id`` and ``deployment_id``.
* Double provisioning is an operator bug and fails loudly
  (``ProvisioningError``) without writing a second registration entry.
* ``deregister_deployment`` appends ``deployment.deregistered``; it
  raises when the chain was never registered and when it is already
  deregistered.
* ``emit_heartbeat`` appends ``deployment.heartbeat``; it raises when
  the chain is not registered or is already deregistered.
* ``current_lifecycle_state`` derives ``unregistered`` / ``registered``
  / ``deregistered`` from the entry stream.
* ``ProvisioningRecord.verify_key_fp`` is the first 16 hex chars of the
  registered entry's ``verify_key`` when a signing key is configured,
  and ``None`` on an unsigned chain.
* All lifecycle writes go through ``AuditTrail.record`` so every chain
  still passes ``verify_chain()``.
"""
from __future__ import annotations

from pathlib import Path

import pytest

from sincor2.obs_skus import audit_trail
from sincor2.obs_skus.audit_trail import AuditTrail, deployment_id_of, generate_keypair
from sincor2.obs_skus.provisioning import (
    PROVISIONING_AGENT_ID,
    ProvisioningError,
    ProvisioningRecord,
    current_lifecycle_state,
    deregister_deployment,
    emit_heartbeat,
    provision_deployment,
)

TS_REG = 1_762_000_000_000
TS_HB = TS_REG + 60_000
TS_DEREG = TS_REG + 120_000


@pytest.fixture(autouse=True)
def _clean_env(monkeypatch):
    # Deliberately leave SINCOR_AUDIT_TRAIL_ENABLED UNSET (global flag
    # off): provisioning must turn capture on explicitly per deployment.
    for var in ("SINCOR_AUDIT_TRAIL_ENABLED", "SINCOR_AUDIT_SIGNING_KEY"):
        monkeypatch.delenv(var, raising=False)
    audit_trail._default_trail = None
    yield
    audit_trail._default_trail = None


@pytest.fixture
def keyed(monkeypatch):
    seed_hex, verify_hex = generate_keypair()
    monkeypatch.setenv("SINCOR_AUDIT_SIGNING_KEY", seed_hex)
    return seed_hex, verify_hex


def _entries(path: Path):
    return AuditTrail(log_path=path, enabled=True).entries()


def _verify_ok(path: Path) -> bool:
    return AuditTrail(log_path=path, enabled=True).verify_chain()["ok"] is True


# ------------------------------------------------------------ provision

def test_provisioning_agent_id_constant():
    assert PROVISIONING_AGENT_ID == "sincor-provisioning"


def test_provision_fresh_path_writes_seq0_registered_entry(tmp_path):
    p = tmp_path / "chain.jsonl"
    rec = provision_deployment("cust-acme", "dep-alpha", p, timestamp_ms=TS_REG)
    entries = _entries(p)
    assert len(entries) == 1
    e = entries[0]
    assert e["seq"] == 0
    assert e["action"] == "deployment.registered"
    assert e["agent_id"] == "sincor-provisioning"
    assert e["agent_id"] == PROVISIONING_AGENT_ID
    assert e["deployment_id"] == "dep-alpha"
    assert e["timestamp_ms"] == TS_REG
    assert e["detail"]["customer_id"] == "cust-acme"
    assert e["detail"]["deployment_id"] == "dep-alpha"
    assert _verify_ok(p)
    assert isinstance(rec, ProvisioningRecord)


def test_provision_record_fields(tmp_path):
    p = tmp_path / "chain.jsonl"
    rec = provision_deployment("cust-acme", "dep-alpha", p, timestamp_ms=TS_REG)
    assert rec.customer_id == "cust-acme"
    assert rec.deployment_id == "dep-alpha"
    assert rec.chain_path == str(p)
    assert rec.registered_at_ms == TS_REG


def test_provision_stamps_deployment_id_of_chain(tmp_path):
    p = tmp_path / "chain.jsonl"
    provision_deployment("cust-acme", "dep-alpha", p, timestamp_ms=TS_REG)
    assert deployment_id_of(_entries(p)) == "dep-alpha"


def test_provision_verify_key_fp_matches_entry_verify_key(tmp_path, keyed):
    _seed, verify_hex = keyed
    p = tmp_path / "chain.jsonl"
    rec = provision_deployment("cust-acme", "dep-alpha", p, timestamp_ms=TS_REG)
    entries = _entries(p)
    assert entries[0]["verify_key"] == verify_hex
    assert rec.verify_key_fp == entries[0]["verify_key"][:16]
    assert rec.verify_key_fp == verify_hex[:16]
    assert len(rec.verify_key_fp) == 16


def test_provision_verify_key_fp_none_when_unsigned(tmp_path):
    p = tmp_path / "chain.jsonl"
    rec = provision_deployment("cust-acme", "dep-alpha", p, timestamp_ms=TS_REG)
    entries = _entries(p)
    assert entries[0]["verify_key"] is None
    assert entries[0]["sig"] is None
    assert rec.verify_key_fp is None
    assert _verify_ok(p)


def test_double_provision_raises_and_writes_nothing_more(tmp_path):
    p = tmp_path / "chain.jsonl"
    provision_deployment("cust-acme", "dep-alpha", p, timestamp_ms=TS_REG)
    with pytest.raises(ProvisioningError):
        provision_deployment("cust-acme", "dep-alpha", p, timestamp_ms=TS_REG + 1)
    entries = _entries(p)
    assert len(entries) == 1
    assert [e["action"] for e in entries] == ["deployment.registered"]
    assert _verify_ok(p)


def test_provision_after_deregister_also_raises(tmp_path):
    """A chain that already has a registration entry must never gain a
    second one, even after deregistration."""
    p = tmp_path / "chain.jsonl"
    provision_deployment("cust-acme", "dep-alpha", p, timestamp_ms=TS_REG)
    deregister_deployment("dep-alpha", p, timestamp_ms=TS_DEREG)
    with pytest.raises(ProvisioningError):
        provision_deployment("cust-acme", "dep-alpha", p, timestamp_ms=TS_DEREG + 1)
    actions = [e["action"] for e in _entries(p)]
    assert actions.count("deployment.registered") == 1


# ------------------------------------------------------------ heartbeat

def test_heartbeat_appends_and_chain_stays_valid(tmp_path, keyed):
    p = tmp_path / "chain.jsonl"
    provision_deployment("cust-acme", "dep-alpha", p, timestamp_ms=TS_REG)
    entry = emit_heartbeat("dep-alpha", p, timestamp_ms=TS_HB)
    assert entry["action"] == "deployment.heartbeat"
    assert entry["agent_id"] == PROVISIONING_AGENT_ID
    assert entry["deployment_id"] == "dep-alpha"
    assert entry["timestamp_ms"] == TS_HB
    entries = _entries(p)
    assert [e["action"] for e in entries] == [
        "deployment.registered",
        "deployment.heartbeat",
    ]
    assert [e["seq"] for e in entries] == [0, 1]
    assert _verify_ok(p)


def test_heartbeat_before_provision_raises(tmp_path):
    p = tmp_path / "chain.jsonl"
    with pytest.raises(ProvisioningError):
        emit_heartbeat("dep-alpha", p, timestamp_ms=TS_HB)
    assert _entries(p) == []


def test_heartbeat_after_deregister_raises(tmp_path):
    p = tmp_path / "chain.jsonl"
    provision_deployment("cust-acme", "dep-alpha", p, timestamp_ms=TS_REG)
    deregister_deployment("dep-alpha", p, timestamp_ms=TS_DEREG)
    with pytest.raises(ProvisioningError):
        emit_heartbeat("dep-alpha", p, timestamp_ms=TS_DEREG + 1)
    actions = [e["action"] for e in _entries(p)]
    assert "deployment.heartbeat" not in actions
    assert _verify_ok(p)


# ------------------------------------------------------------ deregister

def test_deregister_appends_and_chain_stays_valid(tmp_path, keyed):
    p = tmp_path / "chain.jsonl"
    provision_deployment("cust-acme", "dep-alpha", p, timestamp_ms=TS_REG)
    entry = deregister_deployment("dep-alpha", p, timestamp_ms=TS_DEREG)
    assert entry["action"] == "deployment.deregistered"
    assert entry["agent_id"] == PROVISIONING_AGENT_ID
    assert entry["deployment_id"] == "dep-alpha"
    assert entry["timestamp_ms"] == TS_DEREG
    entries = _entries(p)
    assert [e["action"] for e in entries] == [
        "deployment.registered",
        "deployment.deregistered",
    ]
    assert _verify_ok(p)
    assert deployment_id_of(entries) == "dep-alpha"


def test_deregister_before_provision_raises(tmp_path):
    p = tmp_path / "chain.jsonl"
    with pytest.raises(ProvisioningError):
        deregister_deployment("dep-alpha", p, timestamp_ms=TS_DEREG)
    assert _entries(p) == []


def test_second_deregister_raises(tmp_path):
    p = tmp_path / "chain.jsonl"
    provision_deployment("cust-acme", "dep-alpha", p, timestamp_ms=TS_REG)
    deregister_deployment("dep-alpha", p, timestamp_ms=TS_DEREG)
    with pytest.raises(ProvisioningError):
        deregister_deployment("dep-alpha", p, timestamp_ms=TS_DEREG + 1)
    actions = [e["action"] for e in _entries(p)]
    assert actions.count("deployment.deregistered") == 1
    assert _verify_ok(p)


# ------------------------------------------------------------ lifecycle state

def test_current_lifecycle_state_transitions(tmp_path):
    p = tmp_path / "chain.jsonl"
    assert current_lifecycle_state([]) == "unregistered"
    assert current_lifecycle_state(_entries(p)) == "unregistered"

    provision_deployment("cust-acme", "dep-alpha", p, timestamp_ms=TS_REG)
    assert current_lifecycle_state(_entries(p)) == "registered"

    emit_heartbeat("dep-alpha", p, timestamp_ms=TS_HB)
    assert current_lifecycle_state(_entries(p)) == "registered"

    deregister_deployment("dep-alpha", p, timestamp_ms=TS_DEREG)
    assert current_lifecycle_state(_entries(p)) == "deregistered"


def test_current_lifecycle_state_ignores_deregister_before_register():
    entries = [
        {"action": "deployment.deregistered"},
        {"action": "deployment.registered"},
    ]
    assert current_lifecycle_state(entries) == "registered"
    assert current_lifecycle_state([{"action": "deployment.heartbeat"}]) == "unregistered"

"""OBS-02 gap G1 tests: ``deployment_id`` stamped on the audit chain.

Contract under test (OBS-02-METERING-SPEC.md section 5, gap G1):

* ``build_entry(..., deployment_id="dep-x")`` includes ``deployment_id``
  in the hashed/signed body, so the id is hash-bound and signature-bound.
* ``build_entry`` without ``deployment_id`` is byte-identical to the
  legacy entry format (no new key, same hash inputs).
* ``verify_chain`` verifies BOTH formats and reports a tampered
  ``deployment_id`` as a ``hash_mismatch`` failure.
* ``AuditTrail(deployment_id="dep-x")`` stamps every recorded entry.
* ``deployment_id_of(entries)`` returns the chain's single deployment id,
  ``None`` when no entry carries one, and raises ``ValueError`` when
  entries carry conflicting ids (documented behavior: conflicting chain
  identity is a hard error, never a guess).
"""
from __future__ import annotations

import json
from pathlib import Path

import pytest

from sincor2.obs_skus import audit_trail
from sincor2.obs_skus.audit_trail import (
    AuditTrail,
    build_entry,
    deployment_id_of,
    generate_keypair,
)

_GENESIS = b"\x00" * 32


@pytest.fixture(autouse=True)
def _clean_env(monkeypatch):
    for var in ("SINCOR_AUDIT_TRAIL_ENABLED", "SINCOR_AUDIT_SIGNING_KEY"):
        monkeypatch.delenv(var, raising=False)
    monkeypatch.setenv("SINCOR_AUDIT_TRAIL_ENABLED", "1")
    audit_trail._default_trail = None
    yield
    audit_trail._default_trail = None


@pytest.fixture
def keyed(monkeypatch):
    seed_hex, verify_hex = generate_keypair()
    monkeypatch.setenv("SINCOR_AUDIT_SIGNING_KEY", seed_hex)
    return seed_hex, verify_hex


def _trail(tmp_path: Path, name: str = "audit.jsonl", **kw) -> AuditTrail:
    return AuditTrail(log_path=tmp_path / name, **kw)


def _manual_chain(*deployment_ids):
    """Build a hash-linked chain via build_entry; None = legacy entry."""
    entries = []
    prev = _GENESIS
    for i, dep in enumerate(deployment_ids):
        kw = {} if dep is None else {"deployment_id": dep}
        e = build_entry(
            seq=i,
            agent_id="agent-1",
            action=f"step:{i}",
            timestamp_ms=1_700_000_000_000 + i,
            causal_parent=None,
            detail={"i": i},
            prev_hash=prev,
            **kw,
        )
        entries.append(e)
        prev = bytes.fromhex(e["entry_hash"])
    return entries


def _write_chain(tmp_path: Path, entries, name: str = "audit.jsonl") -> Path:
    p = tmp_path / name
    p.write_text(
        "".join(json.dumps(e, sort_keys=True) + "\n" for e in entries),
        encoding="utf-8",
    )
    return p


# ------------------------------------------------------------ build_entry

def test_stamped_entry_carries_field():
    e = build_entry(
        seq=0, agent_id="a", action="act", timestamp_ms=1,
        causal_parent=None, detail={}, prev_hash=_GENESIS,
        deployment_id="dep-x",
    )
    assert e["deployment_id"] == "dep-x"


def test_unstamped_entry_is_legacy_format():
    e = build_entry(
        seq=0, agent_id="a", action="act", timestamp_ms=1,
        causal_parent=None, detail={}, prev_hash=_GENESIS,
    )
    assert "deployment_id" not in e
    assert set(e) == {
        "seq", "agent_id", "action", "timestamp_ms", "causal_parent",
        "detail", "prev_hash", "entry_hash", "sig", "verify_key",
    }


def test_deployment_id_changes_entry_hash():
    """The id is inside the hashed body: same fields, different id (or
    none) must produce a different entry_hash."""
    base = dict(seq=0, agent_id="a", action="act", timestamp_ms=1,
                causal_parent=None, detail={}, prev_hash=_GENESIS)
    legacy = build_entry(**base)
    stamped = build_entry(**base, deployment_id="dep-x")
    other = build_entry(**base, deployment_id="dep-y")
    assert stamped["entry_hash"] != legacy["entry_hash"]
    assert stamped["entry_hash"] != other["entry_hash"]


# ------------------------------------------------------------ verify_chain

def test_stamped_chain_verifies_ok(tmp_path, keyed):
    t = _trail(tmp_path, deployment_id="dep-x")
    for i in range(4):
        t.record(agent_id="agent-1", action=f"step:{i}", detail={"i": i})
    rep = t.verify_chain()
    assert rep["ok"] is True
    assert rep["failures"] == []
    assert rep["entries"] == 4


def test_manual_stamped_chain_verifies_ok(tmp_path):
    p = _write_chain(tmp_path, _manual_chain("dep-x", "dep-x", "dep-x"))
    rep = AuditTrail(log_path=p).verify_chain()
    assert rep["ok"] is True
    assert rep["entries"] == 3


def test_tampered_deployment_id_fails_hash_mismatch(tmp_path, keyed):
    t = _trail(tmp_path, deployment_id="dep-x")
    for i in range(3):
        t.record(agent_id="agent-1", action=f"step:{i}", detail={"i": i})
    lines = t.log_path.read_text(encoding="utf-8").splitlines()
    entry = json.loads(lines[1])
    entry["deployment_id"] = "dep-attacker"
    lines[1] = json.dumps(entry, sort_keys=True)
    t.log_path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    rep = AuditTrail(log_path=t.log_path).verify_chain()
    assert rep["ok"] is False
    kinds = [f["kind"] for f in rep["failures"]]
    assert "hash_mismatch" in kinds
    mismatch_seqs = [f["seq"] for f in rep["failures"]
                     if f["kind"] == "hash_mismatch"]
    assert 1 in mismatch_seqs


def test_removed_deployment_id_fails_hash_mismatch(tmp_path):
    entries = _manual_chain("dep-x", "dep-x")
    del entries[0]["deployment_id"]
    p = _write_chain(tmp_path, entries)
    rep = AuditTrail(log_path=p).verify_chain()
    assert rep["ok"] is False
    assert "hash_mismatch" in [f["kind"] for f in rep["failures"]]


def test_legacy_chain_still_verifies_ok(tmp_path, keyed):
    t = _trail(tmp_path)  # no deployment_id: today's behavior exactly
    for i in range(3):
        t.record(agent_id="agent-1", action=f"step:{i}", detail={"i": i})
    rep = t.verify_chain()
    assert rep["ok"] is True
    assert rep["failures"] == []
    for e in t.entries():
        assert "deployment_id" not in e


def test_mixed_legacy_and_stamped_chain_verifies_ok(tmp_path):
    """Legacy entries (no field) alongside stamped ones must verify with
    no KeyError and no hash_mismatch."""
    p = _write_chain(tmp_path, _manual_chain(None, "dep-x", None, "dep-x"))
    rep = AuditTrail(log_path=p).verify_chain()
    assert rep["ok"] is True
    assert rep["entries"] == 4


# ------------------------------------------------------------ AuditTrail

def test_audit_trail_stamps_every_recorded_entry(tmp_path, keyed):
    t = _trail(tmp_path, deployment_id="dep-x")
    assert t.deployment_id == "dep-x"
    for i in range(3):
        e = t.record(agent_id="agent-1", action=f"step:{i}")
        assert e["deployment_id"] == "dep-x"
    entries = t.entries()
    assert len(entries) == 3
    assert all(e["deployment_id"] == "dep-x" for e in entries)
    assert t.verify_chain()["ok"] is True


def test_audit_trail_default_deployment_id_is_none(tmp_path):
    t = _trail(tmp_path)
    assert t.deployment_id is None
    e = t.record(agent_id="agent-1", action="step:0")
    assert "deployment_id" not in e


def test_two_trails_have_disjoint_identities(tmp_path, keyed):
    tx = _trail(tmp_path, "x.jsonl", deployment_id="dep-x")
    ty = _trail(tmp_path, "y.jsonl", deployment_id="dep-y")
    for i in range(2):
        tx.record(agent_id="agent-1", action=f"step:{i}")
        ty.record(agent_id="agent-1", action=f"step:{i}")
    ids_x = {e["deployment_id"] for e in tx.entries()}
    ids_y = {e["deployment_id"] for e in ty.entries()}
    assert ids_x == {"dep-x"}
    assert ids_y == {"dep-y"}
    assert ids_x.isdisjoint(ids_y)
    assert deployment_id_of(tx.entries()) != deployment_id_of(ty.entries())
    assert tx.verify_chain()["ok"] is True
    assert ty.verify_chain()["ok"] is True


# ------------------------------------------------------------ deployment_id_of

def test_deployment_id_of_legacy_chain_returns_none(tmp_path):
    t = _trail(tmp_path)
    t.record(agent_id="agent-1", action="step:0")
    assert deployment_id_of(t.entries()) is None


def test_deployment_id_of_empty_returns_none():
    assert deployment_id_of([]) is None


def test_deployment_id_of_agreeing_mixed_chain_returns_id():
    entries = _manual_chain(None, "dep-x", "dep-x", None)
    assert deployment_id_of(entries) == "dep-x"


def test_deployment_id_of_all_stamped_returns_id():
    entries = _manual_chain("dep-x", "dep-x")
    assert deployment_id_of(entries) == "dep-x"


def test_deployment_id_of_conflicting_ids_raises_value_error():
    """Documented behavior: conflicting deployment_ids on one chain are a
    hard error (ValueError) — chain identity is untrustworthy, the meter
    must not guess."""
    entries = _manual_chain("dep-x", "dep-y")
    with pytest.raises(ValueError):
        deployment_id_of(entries)

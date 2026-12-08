"""OBS-02 G2 signing-policy tests.

Fixtures are plain entry dicts built with audit_trail.build_entry and
real generated Ed25519 keypairs, so signed fixtures verify for real.
"""
from __future__ import annotations

import pytest
from nacl.signing import SigningKey

from sincor2.obs_skus.audit_trail import build_entry, generate_keypair
from sincor2.obs_skus.signing_policy import (
    SigningException,
    classify_chain_signing,
    metering_signing_gate,
)

_GENESIS = b"\x00" * 32
NOW = 1_760_000_000_000


def _sk(seed_hex: str) -> SigningKey:
    return SigningKey(bytes.fromhex(seed_hex))


def _chain(signing_keys) -> list:
    """Build a hash-chained list; each item is a SigningKey or None."""
    entries = []
    prev = _GENESIS
    for i, sk in enumerate(signing_keys):
        e = build_entry(
            seq=i,
            agent_id="agent-1",
            action=f"step:{i}",
            timestamp_ms=NOW + i,
            causal_parent=None,
            detail={"i": i},
            prev_hash=prev,
            signing_key=sk,
        )
        entries.append(e)
        prev = bytes.fromhex(e["entry_hash"])
    return entries


@pytest.fixture
def keys():
    seed_a, verify_a = generate_keypair()
    seed_b, verify_b = generate_keypair()
    return (_sk(seed_a), verify_a), (_sk(seed_b), verify_b)


def _exception(deployment_id="dep-1", customer_id="cust-1", **kw):
    return SigningException(
        deployment_id=deployment_id,
        customer_id=customer_id,
        reason=kw.get("reason", "legacy unsigned deployment, founder-approved"),
        approved_by=kw.get("approved_by", "founder"),
        recorded_at_ms=kw.get("recorded_at_ms", NOW),
    )


# ---------------------------------------------------------------- classification

def test_fully_signed_single_key_classified_signed(keys):
    (ska, _), _ = keys
    result = classify_chain_signing(_chain([ska, ska, ska]))
    assert result.status == "signed"
    assert result.signed_count == 3
    assert result.unsigned_count == 0
    assert result.total_count == 3
    assert len(result.verify_key_fingerprints) == 1
    assert len(result.verify_key_fingerprints[0]) == 16


def test_unsigned_chain_classified_unsigned():
    result = classify_chain_signing(_chain([None, None]))
    assert result.status == "unsigned"
    assert result.signed_count == 0
    assert result.unsigned_count == 2
    assert result.verify_key_fingerprints == []


def test_mixed_chain_classified_mixed(keys):
    (ska, _), _ = keys
    result = classify_chain_signing(_chain([ska, None, ska]))
    assert result.status == "mixed"
    assert result.signed_count == 2
    assert result.unsigned_count == 1


def test_rotation_classified_multi_key_with_ordered_fingerprints(keys):
    (ska, va), (skb, vb) = keys
    result = classify_chain_signing(_chain([ska, ska, skb, skb]))
    # Documented definition: clean forward rotation (A-block then B-block)
    # is "multi_key", NOT "inconsistent_key".
    assert result.status == "multi_key"
    assert result.signed_count == 4
    assert result.unsigned_count == 0
    assert result.verify_key_fingerprints == [va[:16], vb[:16]]


def test_return_to_previous_key_is_inconsistent(keys):
    (ska, va), (skb, vb) = keys
    result = classify_chain_signing(_chain([ska, skb, ska]))
    assert result.status == "inconsistent_key"
    assert result.verify_key_fingerprints == [va[:16], vb[:16]]


def test_empty_chain_classified_empty():
    result = classify_chain_signing([])
    assert result.status == "empty"
    assert result.total_count == 0
    assert result.signed_count == 0
    assert result.unsigned_count == 0


def test_bad_signature_not_counted_as_signed(keys):
    (ska, _), _ = keys
    entries = _chain([ska, ska])
    entries[1] = dict(entries[1], sig="00" * 64)
    result = classify_chain_signing(entries)
    assert result.bad_signature_count == 1
    assert result.signed_count == 1


# ---------------------------------------------------------------- gate: signed

def test_fully_signed_single_key_passes_gate_no_flag(keys):
    (ska, _), _ = keys
    decision = metering_signing_gate(_chain([ska, ska]), "dep-1", "cust-1", [])
    assert decision.billable_ok is True
    assert decision.flags == []
    assert "UNSIGNED_CHAIN_EXCEPTION" not in decision.flags


def test_rotation_passes_gate(keys):
    (ska, _), (skb, _) = keys
    decision = metering_signing_gate(
        _chain([ska, ska, skb]), "dep-1", "cust-1", []
    )
    assert decision.billable_ok is True
    assert decision.flags == []


def test_inconsistent_key_fails_gate(keys):
    (ska, _), (skb, _) = keys
    decision = metering_signing_gate(
        _chain([ska, skb, ska]), "dep-1", "cust-1", []
    )
    assert decision.billable_ok is False
    assert decision.reason  # documented reason string present


def test_bad_signature_fails_gate(keys):
    (ska, _), _ = keys
    entries = _chain([ska, ska])
    entries[0] = dict(entries[0], sig="00" * 64)
    decision = metering_signing_gate(entries, "dep-1", "cust-1", [])
    assert decision.billable_ok is False


# ---------------------------------------------------------------- gate: unsigned + exception

def test_unsigned_fails_gate_without_exception():
    decision = metering_signing_gate(_chain([None, None]), "dep-1", "cust-1", [])
    assert decision.billable_ok is False
    assert decision.flags == []
    assert decision.reason


def test_unsigned_passes_with_matching_exception_and_flag():
    decision = metering_signing_gate(
        _chain([None, None]), "dep-1", "cust-1", [_exception()]
    )
    assert decision.billable_ok is True
    assert "UNSIGNED_CHAIN_EXCEPTION" in decision.flags


def test_exception_for_different_deployment_does_not_unlock():
    decision = metering_signing_gate(
        _chain([None]), "dep-1", "cust-1",
        [_exception(deployment_id="dep-other")],
    )
    assert decision.billable_ok is False
    assert "UNSIGNED_CHAIN_EXCEPTION" not in decision.flags


def test_exception_for_different_customer_does_not_unlock():
    decision = metering_signing_gate(
        _chain([None]), "dep-1", "cust-1",
        [_exception(customer_id="cust-other")],
    )
    assert decision.billable_ok is False


def test_exception_as_plain_dict_also_matches():
    exc = {
        "deployment_id": "dep-1",
        "customer_id": "cust-1",
        "reason": "legacy",
        "approved_by": "founder",
        "recorded_at_ms": NOW,
    }
    decision = metering_signing_gate(_chain([None]), "dep-1", "cust-1", [exc])
    assert decision.billable_ok is True
    assert "UNSIGNED_CHAIN_EXCEPTION" in decision.flags


# ---------------------------------------------------------------- gate: strict cases

def test_mixed_chain_fails_gate(keys):
    (ska, _), _ = keys
    decision = metering_signing_gate(_chain([ska, None]), "dep-1", "cust-1", [])
    assert decision.billable_ok is False
    assert decision.reason


def test_mixed_chain_fails_even_with_exception(keys):
    (ska, _), _ = keys
    decision = metering_signing_gate(
        _chain([ska, None]), "dep-1", "cust-1", [_exception()]
    )
    assert decision.billable_ok is False


def test_empty_entry_list_fails_closed():
    decision = metering_signing_gate([], "dep-1", "cust-1", [])
    assert decision.billable_ok is False
    assert decision.reason


def test_empty_entry_list_fails_closed_even_with_exception():
    decision = metering_signing_gate([], "dep-1", "cust-1", [_exception()])
    assert decision.billable_ok is False

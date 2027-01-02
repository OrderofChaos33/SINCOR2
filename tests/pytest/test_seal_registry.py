"""SEAL registry — consumed-nonce / revocation store tests.

Covers sincor2.onchain.seal_registry directly (status lifecycle,
atomic consume, revocation, persistence, fail-closed on a malformed
store) and the paid authorization-verify endpoint wired to it
(sincor2.x402_authorize_verify.serve_authorize_verify with an
injected registry): plain verify reports without consuming,
consume:true spends the record exactly once, a second presentation
fails, revocation blocks, and the disabled mode keeps the honest
"not_checked" report. All offline with synthetic approver keys.
"""

import pytest

from sincor2.onchain.fee_authorization import (
    AuthorizationError,
    demo_record,
    sign_record,
)
from sincor2.onchain.seal_registry import (
    SealRegistry,
    SealRegistryError,
)
from sincor2.x402_authorize_verify import serve_authorize_verify
from fee_auth_test_helpers import synthetic_approvers

CHAIN = 84532
TOKEN_IN = "0x4200000000000000000000000000000000000006"
TOKEN_OUT = "0x036CbD53842c5426634e7929541eC2318f3dCF7e"
TREASURY = "0x09E2891432827D8835d2E9b83B25e2a5ba9612Ac"
NOW = 1_800_000_000


def _record(nonce="registry-nonce-1"):
    ap = synthetic_approvers(3, seed=0xBEEF)
    rec = demo_record(chain_id=CHAIN, token_in=TOKEN_IN,
                      token_out=TOKEN_OUT, treasury=TREASURY,
                      approvers=ap, quorum=2, nonce=nonce, now=NOW)
    return rec, ap


def _payload(rec, ap, **extra):
    body = rec.canonical_dict()
    body["signatures"] = [sign_record(rec, a) for a in ap[:2]]
    payload = {"record": body}
    payload.update(extra)
    return payload


@pytest.fixture()
def registry(tmp_path):
    return SealRegistry(str(tmp_path / "seal-registry.json"))


# --- store lifecycle ----------------------------------------------------------

def test_status_of_unseen_record_is_unused(registry):
    rec, _ = _record()
    st = registry.status(rec)
    assert st["state"] == "unused"
    assert st["single_use"] == "unused"
    assert st["revocation"] == "not_revoked"
    assert st["record_id"] == rec.record_id()
    assert st["nonce"] == rec.nonce


def test_consume_marks_record_consumed(registry):
    rec, _ = _record()
    registry.consume(rec, actor="test")
    st = registry.status(rec)
    assert st["single_use"] == "consumed"
    assert st["state"] == "consumed"
    assert st["consumed_at"]


def test_second_consume_raises(registry):
    rec, _ = _record()
    registry.consume(rec, actor="test")
    with pytest.raises(AuthorizationError, match="already consumed"):
        registry.consume(rec, actor="test")


def test_revoke_unseen_record_then_consume_raises(registry):
    rec, _ = _record()
    registry.revoke(rec, reason="approver key retired", actor="test")
    st = registry.status(rec)
    assert st["revocation"] == "revoked"
    assert st["revoke_reason"] == "approver key retired"
    with pytest.raises(AuthorizationError, match="revoked"):
        registry.consume(rec, actor="test")


def test_revoke_after_consume_keeps_both_facts(registry):
    rec, _ = _record()
    registry.consume(rec, actor="test")
    registry.revoke(rec, reason="post-incident", actor="test")
    st = registry.status(rec)
    assert st["single_use"] == "consumed"
    assert st["revocation"] == "revoked"
    assert st["consumed_at"]
    assert st["revoked_at"]


def test_state_persists_across_instances(tmp_path):
    path = str(tmp_path / "seal-registry.json")
    rec, _ = _record()
    SealRegistry(path).consume(rec, actor="test")
    st = SealRegistry(path).status(rec)
    assert st["single_use"] == "consumed"


def test_malformed_store_fails_closed(tmp_path):
    path = tmp_path / "seal-registry.json"
    path.write_text("{not json", encoding="utf-8")
    rec, _ = _record()
    with pytest.raises(SealRegistryError):
        SealRegistry(str(path)).status(rec)


def test_distinct_records_are_independent(registry):
    rec_a, _ = _record(nonce="nonce-a")
    rec_b, _ = _record(nonce="nonce-b")
    registry.consume(rec_a, actor="test")
    assert registry.status(rec_a)["single_use"] == "consumed"
    assert registry.status(rec_b)["single_use"] == "unused"


# --- endpoint wiring ------------------------------------------------------------

def test_endpoint_plain_verify_reports_without_consuming(registry):
    rec, ap = _record()
    status, body = serve_authorize_verify(
        _payload(rec, ap), now=NOW, registry=registry)
    assert status == 200
    assert body["valid"] is True
    assert body["store_status"] == "checked"
    assert body["checks"]["single_use"] == "unused"
    assert body["checks"]["revocation"] == "not_revoked"
    assert body["consumed_now"] is False
    assert body["signature_scheme"] == "eip712"
    # A plain verify must NOT spend the record.
    assert registry.status(rec)["single_use"] == "unused"


def test_endpoint_consume_then_second_presentation_fails(registry):
    rec, ap = _record()
    status, body = serve_authorize_verify(
        _payload(rec, ap, consume=True), now=NOW, registry=registry)
    assert status == 200
    assert body["valid"] is True
    assert body["consumed_now"] is True
    assert body["checks"]["single_use"] == "consumed"

    # Replay: the same record presented again must fail.
    status, body = serve_authorize_verify(
        _payload(rec, ap, consume=True), now=NOW, registry=registry)
    assert status == 200
    assert body["valid"] is False
    assert body["checks"]["single_use"] == "consumed"
    assert any("consumed" in r for r in body["reasons"])

    # And a plain verify after consumption reports it too.
    status, body = serve_authorize_verify(
        _payload(rec, ap), now=NOW, registry=registry)
    assert body["valid"] is False
    assert body["checks"]["single_use"] == "consumed"


def test_endpoint_revoked_record_fails(registry):
    rec, ap = _record()
    registry.revoke(rec, reason="superseded", actor="test")
    status, body = serve_authorize_verify(
        _payload(rec, ap), now=NOW, registry=registry)
    assert status == 200
    assert body["valid"] is False
    assert body["checks"]["revocation"] == "revoked"
    assert any("revoked" in r for r in body["reasons"])


def test_endpoint_failed_verification_never_consumes(registry):
    rec, ap = _record()
    payload = _payload(rec, ap, consume=True)
    payload["record"]["signatures"] = payload["record"]["signatures"][:1]
    status, body = serve_authorize_verify(
        payload, now=NOW, registry=registry)
    assert body["valid"] is False
    assert registry.status(rec)["single_use"] == "unused"


def test_endpoint_registry_disabled_reports_not_checked():
    rec, ap = _record()
    status, body = serve_authorize_verify(
        _payload(rec, ap), now=NOW, registry=None)
    assert status == 200
    assert body["valid"] is True
    assert body["store_status"] == "not_checked"
    assert body["checks"]["single_use"] == "not_checked"
    assert body["checks"]["revocation"] == "not_checked"

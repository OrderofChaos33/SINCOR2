"""Tests for the transfer-shaped authorization record profile.

All offline: synthetic approver keys (deterministic, in-memory only),
no RPC, no real owner key material anywhere.  Mirrors the style of
tests/pytest/test_fee_authorization.py for the v1 envelope profile.
"""

import pytest

from sincor2.onchain.fee_authorization import (
    AuthorizationError,
    demo_record,
    sign_record,
    verify_authorization,
)
from sincor2.onchain.transfer_authorization import (
    RUN_MANIFEST_KIND,
    TRANSFER_CAPABILITY,
    TransferRecord,
    build_run_manifest,
    check_transfer_binding,
    demo_transfer_record,
    sign_transfer_record,
    verify_run_manifest,
    verify_transfer,
)
from fee_auth_test_helpers import synthetic_approvers

CHAIN = 84532  # Base Sepolia
TOKEN = "0x036CbD53842c5426634e7929541eC2318f3dCF7e"  # USDC (Sepolia)
PAYEE = "0x" + "42" * 20
TREASURY = "0x09E2891432827D8835d2E9b83B25e2a5ba9612Ac"
RESOURCE = "svc:agentpay:settlement-run-7841"
AMOUNT = 25_000000  # 25 USDC, 6 decimals
NOW = 1_800_000_000


def _approvers(n=3):
    return synthetic_approvers(n, seed=0x7EA5)


def _record(approvers, **kw):
    params = dict(chain_id=CHAIN, token=TOKEN, payee=PAYEE,
                  resource=RESOURCE, treasury=TREASURY,
                  amount_wei=AMOUNT, approvers=approvers, quorum=2,
                  nonce="transfer-nonce-1", now=NOW)
    params.update(kw)
    return demo_transfer_record(**params)


def _sigs(record, approvers):
    return [sign_transfer_record(record, a) for a in approvers]


def _tampered(record, **changes):
    return TransferRecord(
        **{**record.canonical_dict(), **changes})


# --- verification ----------------------------------------------------------

def test_valid_quorum_verifies():
    ap = _approvers()
    rec = _record(ap)
    out = verify_transfer(rec, _sigs(rec, ap[:2]), now=NOW)
    assert out is rec


def test_more_sigs_than_quorum_ok():
    ap = _approvers()
    rec = _record(ap)
    assert verify_transfer(rec, _sigs(rec, ap), now=NOW) is rec


def test_expired_rejected():
    ap = _approvers()
    rec = _record(ap, ttl_secs=10)
    with pytest.raises(AuthorizationError, match="expired"):
        verify_transfer(rec, _sigs(rec, ap[:2]), now=NOW + 3600)


def test_not_yet_valid_rejected():
    ap = _approvers()
    rec = demo_transfer_record(
        chain_id=CHAIN, token=TOKEN, payee=PAYEE, resource=RESOURCE,
        treasury=TREASURY, amount_wei=AMOUNT, approvers=ap, quorum=2,
        nonce="future", now=NOW + 10_000)
    with pytest.raises(AuthorizationError, match="not yet valid"):
        verify_transfer(rec, _sigs(rec, ap[:2]), now=NOW)


def test_wrong_capability_rejected():
    ap = _approvers()
    rec = _record(ap)
    bad = _tampered(rec, capability="sincor.fee-conversion.v1")
    with pytest.raises(AuthorizationError, match="capability"):
        verify_transfer(bad, _sigs(bad, ap[:2]), now=NOW)


def test_non_approver_sig_does_not_count():
    ap = _approvers(3)
    outsider = _approvers(1)[0]
    rec = _record(ap)
    sigs = [sign_transfer_record(rec, ap[0]),
            sign_transfer_record(rec, outsider)]
    with pytest.raises(AuthorizationError, match="quorum not met"):
        verify_transfer(rec, sigs, now=NOW)


def test_duplicate_approver_counts_once():
    ap = _approvers()
    rec = _record(ap)
    sigs = [sign_transfer_record(rec, ap[0]),
            sign_transfer_record(rec, ap[0])]
    with pytest.raises(AuthorizationError, match="quorum not met"):
        verify_transfer(rec, sigs, now=NOW)


def test_tampered_amount_rejected():
    ap = _approvers()
    rec = _record(ap)
    sigs = _sigs(rec, ap[:2])
    bad = _tampered(rec, amount_wei=AMOUNT + 1)
    with pytest.raises(AuthorizationError, match="quorum not met"):
        verify_transfer(bad, sigs, now=NOW)


def test_tampered_payee_rejected():
    ap = _approvers()
    rec = _record(ap)
    sigs = _sigs(rec, ap[:2])
    bad = _tampered(rec, payee="0x" + "ab" * 20)
    with pytest.raises(AuthorizationError, match="quorum not met"):
        verify_transfer(bad, sigs, now=NOW)


def test_tampered_resource_rejected():
    ap = _approvers()
    rec = _record(ap)
    sigs = _sigs(rec, ap[:2])
    bad = _tampered(rec, resource="svc:agentpay:settlement-run-9999")
    with pytest.raises(AuthorizationError, match="quorum not met"):
        verify_transfer(bad, sigs, now=NOW)


def test_tampered_token_rejected():
    ap = _approvers()
    rec = _record(ap)
    sigs = _sigs(rec, ap[:2])
    bad = _tampered(rec, token="0x" + "cd" * 20)
    with pytest.raises(AuthorizationError, match="quorum not met"):
        verify_transfer(bad, sigs, now=NOW)


def test_tampered_treasury_rejected():
    ap = _approvers()
    rec = _record(ap)
    sigs = _sigs(rec, ap[:2])
    bad = _tampered(rec, treasury="0x" + "ee" * 20)
    with pytest.raises(AuthorizationError, match="quorum not met"):
        verify_transfer(bad, sigs, now=NOW)


def test_malformed_signature_rejected():
    ap = _approvers()
    rec = _record(ap)
    with pytest.raises(AuthorizationError):
        verify_transfer(rec, ["0xdeadbeef"], now=NOW)


def test_garbage_signature_rejected():
    ap = _approvers()
    rec = _record(ap)
    with pytest.raises(AuthorizationError):
        verify_transfer(rec, ["0x" + "11" * 65], now=NOW)


def test_non_string_signature_rejected():
    ap = _approvers()
    rec = _record(ap)
    good = _sigs(rec, ap[:2])[0]
    with pytest.raises(AuthorizationError, match="hex string"):
        verify_transfer(rec, [None, good], now=NOW)


# --- construction guards -----------------------------------------------------

def test_quorum_above_approvers_rejected_at_construction():
    ap = _approvers(2)
    with pytest.raises(AuthorizationError, match="quorum exceeds"):
        _record(ap, quorum=3)


def test_expiry_before_start_rejected_at_construction():
    ap = _approvers()
    with pytest.raises(AuthorizationError, match="expires_at"):
        TransferRecord(
            capability=TRANSFER_CAPABILITY, amount_wei=AMOUNT, token=TOKEN,
            payee=PAYEE, resource=RESOURCE, chain_id=CHAIN,
            treasury=TREASURY, nonce="x", not_before=NOW + 100,
            expires_at=NOW, approvers=tuple(a.address for a in ap),
            quorum=1, receipt_owner=TREASURY)


def test_nonpositive_amount_rejected_at_construction():
    ap = _approvers()
    for amount in (0, -1):
        with pytest.raises(AuthorizationError, match="amount_wei"):
            _record(ap, amount_wei=amount)


def test_empty_resource_rejected_at_construction():
    ap = _approvers()
    with pytest.raises(AuthorizationError, match="resource"):
        _record(ap, resource="  ")


def test_empty_nonce_rejected_at_construction():
    ap = _approvers()
    with pytest.raises(AuthorizationError, match="nonce"):
        _record(ap, nonce="")


def test_auth_hash_deterministic_and_nonce_sensitive():
    ap = _approvers()
    r1 = _record(ap, nonce="n1")
    r2 = _record(ap, nonce="n1")
    r3 = _record(ap, nonce="n2")
    assert r1.auth_hash() == r2.auth_hash()
    assert r1.auth_hash() != r3.auth_hash()


def test_address_normalization_case_insensitive():
    ap = _approvers()
    rec = _record(ap, treasury=TREASURY.upper(), payee=PAYEE.upper())
    assert rec.treasury == TREASURY.lower()
    assert rec.payee == PAYEE.lower()


def test_canonical_roundtrip_preserves_hash():
    ap = _approvers()
    rec = _record(ap)
    rebuilt = TransferRecord.from_canonical_dict(rec.canonical_dict())
    assert rebuilt.auth_hash() == rec.auth_hash()
    assert rebuilt.canonical_dict() == rec.canonical_dict()


# --- domain separation: no cross-replay with the v1 envelope -----------------

def test_transfer_sigs_do_not_verify_as_fee_authorization():
    ap = _approvers()
    trec = _record(ap)
    tsigs = _sigs(trec, ap[:2])
    frec = demo_record(chain_id=CHAIN, token_in=TOKEN, token_out=TOKEN,
                       treasury=TREASURY, approvers=ap, quorum=2,
                       nonce="fee-nonce-1", now=NOW)
    with pytest.raises(AuthorizationError):
        verify_authorization(frec, tsigs, now=NOW)


def test_fee_sigs_do_not_verify_as_transfer():
    ap = _approvers()
    frec = demo_record(chain_id=CHAIN, token_in=TOKEN, token_out=TOKEN,
                       treasury=TREASURY, approvers=ap, quorum=2,
                       nonce="fee-nonce-1", now=NOW)
    fsigs = [sign_record(frec, a) for a in ap[:2]]
    trec = _record(ap)
    with pytest.raises(AuthorizationError):
        verify_transfer(trec, fsigs, now=NOW)


# --- exact binding (the transfer-shaped scope check) --------------------------

def _binding_kwargs(**kw):
    base = dict(chain_id=CHAIN, token=TOKEN, payee=PAYEE,
                treasury=TREASURY, amount_wei=AMOUNT, resource=RESOURCE)
    base.update(kw)
    return base


def test_binding_exact_match_ok():
    ap = _approvers()
    rec = _record(ap)
    check_transfer_binding(rec, **_binding_kwargs())  # must not raise


def test_binding_amount_one_wei_under_rejected():
    # Exact means exact: underpaying fails too, not just overpaying.
    ap = _approvers()
    rec = _record(ap)
    with pytest.raises(AuthorizationError, match="amount"):
        check_transfer_binding(rec, **_binding_kwargs(
            amount_wei=AMOUNT - 1))


def test_binding_amount_one_wei_over_rejected():
    ap = _approvers()
    rec = _record(ap)
    with pytest.raises(AuthorizationError, match="amount"):
        check_transfer_binding(rec, **_binding_kwargs(
            amount_wei=AMOUNT + 1))


def test_binding_wrong_payee_rejected():
    ap = _approvers()
    rec = _record(ap)
    with pytest.raises(AuthorizationError, match="payee"):
        check_transfer_binding(rec, **_binding_kwargs(
            payee="0x" + "ab" * 20))


def test_binding_wrong_resource_rejected():
    ap = _approvers()
    rec = _record(ap)
    with pytest.raises(AuthorizationError, match="resource"):
        check_transfer_binding(rec, **_binding_kwargs(
            resource="svc:agentpay:settlement-run-9999"))


def test_binding_wrong_chain_rejected():
    ap = _approvers()
    rec = _record(ap)
    with pytest.raises(AuthorizationError, match="chain"):
        check_transfer_binding(rec, **_binding_kwargs(chain_id=8453))


def test_binding_wrong_token_rejected():
    ap = _approvers()
    rec = _record(ap)
    with pytest.raises(AuthorizationError, match="token"):
        check_transfer_binding(rec, **_binding_kwargs(
            token="0x" + "cd" * 20))


def test_binding_wrong_treasury_rejected():
    ap = _approvers()
    rec = _record(ap)
    with pytest.raises(AuthorizationError, match="treasury"):
        check_transfer_binding(rec, **_binding_kwargs(
            treasury="0x" + "ee" * 20))


# --- run-manifest binding ------------------------------------------------------

def _manifest(ap=None, **kw):
    ap = ap or _approvers()
    rec = _record(ap, **kw)
    sigs = _sigs(rec, ap[:2])
    return rec, build_run_manifest(rec, sigs, run_id="run-7841", now=NOW)


def test_manifest_shape():
    _, manifest = _manifest()
    assert manifest["kind"] == RUN_MANIFEST_KIND
    assert manifest["transfer"]["amount_wei"] == AMOUNT
    assert manifest["transfer"]["resource"] == RESOURCE
    assert manifest["authorization_hash"].startswith("0x")


def test_manifest_verifies_and_journals_nonce():
    rec, manifest = _manifest()
    nonces = set()
    out = verify_run_manifest(manifest, used_nonces=nonces, now=NOW)
    assert out.auth_hash() == rec.auth_hash()
    assert rec.nonce in nonces


def test_manifest_replay_rejected():
    _, manifest = _manifest()
    nonces = set()
    verify_run_manifest(manifest, used_nonces=nonces, now=NOW)
    with pytest.raises(AuthorizationError, match="already used"):
        verify_run_manifest(manifest, used_nonces=nonces, now=NOW)


def test_manifest_requires_nonce_journal():
    _, manifest = _manifest()
    with pytest.raises(TypeError):
        verify_run_manifest(manifest, now=NOW)


def test_manifest_tampered_hash_rejected():
    _, manifest = _manifest()
    manifest["authorization_hash"] = "0x" + "00" * 32
    with pytest.raises(AuthorizationError, match="does not match"):
        verify_run_manifest(manifest, used_nonces=set(), now=NOW)


def test_manifest_tampered_amount_rejected():
    _, manifest = _manifest()
    manifest["transfer"]["amount_wei"] = AMOUNT + 1
    with pytest.raises(AuthorizationError, match="amount"):
        verify_run_manifest(manifest, used_nonces=set(), now=NOW)


def test_manifest_tampered_resource_rejected():
    _, manifest = _manifest()
    manifest["transfer"]["resource"] = "svc:agentpay:settlement-run-9999"
    with pytest.raises(AuthorizationError, match="resource"):
        verify_run_manifest(manifest, used_nonces=set(), now=NOW)


def test_manifest_tampered_embedded_record_rejected():
    _, manifest = _manifest()
    manifest["authorization"]["amount_wei"] = AMOUNT + 1
    with pytest.raises(AuthorizationError, match="does not match"):
        verify_run_manifest(manifest, used_nonces=set(), now=NOW)


def test_manifest_wrong_kind_rejected():
    _, manifest = _manifest()
    manifest["kind"] = "fee-conversion-authorized-manifest"
    with pytest.raises(AuthorizationError, match="kind"):
        verify_run_manifest(manifest, used_nonces=set(), now=NOW)


def test_manifest_expired_record_rejected():
    _, manifest = _manifest(ttl_secs=10)
    with pytest.raises(AuthorizationError, match="expired"):
        verify_run_manifest(manifest, used_nonces=set(), now=NOW + 3600)

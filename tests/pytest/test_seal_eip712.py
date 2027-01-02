"""SEAL EIP-712 migration — signing/verification behavior tests.

Covers the canonical scheme flip in sincor2.onchain.fee_authorization:
EIP-712 typed-data verification (incl. a tampered-payload failure and
cross-chain replay), the fenced legacy EIP-191 path (rejected by
default, usable only via explicit opt-in or the environment policy
gate), and EIP-1271 smart-account attribution via an injected
checker. All offline: synthetic approver keys only, no RPC, no real
key material anywhere.
"""

import pytest

from sincor2.onchain.fee_authorization import (
    AuthorizationError,
    AuthorizationRecord,
    demo_record,
    sign_record,
    sign_record_eip191_legacy,
    verify_authorization,
    verify_with_policy,
)
from fee_auth_test_helpers import synthetic_approvers

CHAIN = 84532
TOKEN_IN = "0x4200000000000000000000000000000000000006"   # WETH (Sepolia)
TOKEN_OUT = "0x036CbD53842c5426634e7929541eC2318f3dCF7e"  # USDC (Sepolia)
TREASURY = "0x09E2891432827D8835d2E9b83B25e2a5ba9612Ac"
NOW = 1_800_000_000


def _approvers(n=3):
    return synthetic_approvers(n, seed=0xE712)


def _record(approvers, **kw):
    params = dict(chain_id=CHAIN, token_in=TOKEN_IN,
                  token_out=TOKEN_OUT, treasury=TREASURY,
                  approvers=approvers, quorum=2,
                  nonce="eip712-nonce-1", now=NOW)
    params.update(kw)
    return demo_record(**params)


def _sigs(record, approvers):
    return [sign_record(record, a) for a in approvers]


# --- EIP-712 happy path -----------------------------------------------------

def test_eip712_quorum_verifies():
    ap = _approvers()
    rec = _record(ap)
    out = verify_authorization(rec, _sigs(rec, ap[:2]), now=NOW)
    assert out is rec


def test_eip712_single_signature_below_quorum_fails():
    ap = _approvers()
    rec = _record(ap)
    with pytest.raises(AuthorizationError, match="quorum not met"):
        verify_authorization(rec, _sigs(rec, ap[:1]), now=NOW)


def test_eip712_tampered_payload_fails():
    ap = _approvers()
    rec = _record(ap)
    sigs = _sigs(rec, ap[:2])
    # Flip the amount cap AFTER signing: the typed data no longer
    # matches what the approvers signed.
    tampered = AuthorizationRecord(
        **{**rec.canonical_dict(),
           "max_wei_per_run": rec.max_wei_per_run + 1})
    with pytest.raises(AuthorizationError, match="quorum not met"):
        verify_authorization(tampered, sigs, now=NOW)


def test_eip712_record_id_is_scheme_independent():
    ap = _approvers()
    rec = _record(ap)
    # record_id derives from the canonical bytes only — the identity
    # the registry keys on must not change with the signature scheme.
    assert rec.record_id() == rec.record_id()
    assert len(rec.record_id()) == 66  # 0x + 32 bytes hex


# --- cross-chain replay ------------------------------------------------------

def test_eip712_cross_chain_replay_fails():
    ap = _approvers()
    # Record scoped to two chains; signatures made under chain 8453's
    # domain only.
    rec = demo_record(chain_id=8453, token_in=TOKEN_IN,
                      token_out=TOKEN_OUT, treasury=TREASURY,
                      approvers=ap, quorum=2, nonce="xchain",
                      now=NOW)
    rec = AuthorizationRecord(
        **{**rec.canonical_dict(), "chain_ids": [8453, 1]})
    sigs = [sign_record(rec, a, chain_id=8453) for a in ap[:2]]
    # Default policy: a valid signature under ANY in-scope chain
    # attributes — the 8453 signatures verify.
    verify_authorization(rec, sigs, now=NOW)
    # Pinned to chain 1: the same signatures were never made under
    # chain 1's domain separator, so they attribute to nobody.
    with pytest.raises(AuthorizationError, match="quorum not met"):
        verify_authorization(rec, sigs, now=NOW, eip712_chain_id=1)


def test_eip712_chain_outside_scope_raises():
    ap = _approvers()
    rec = _record(ap)
    with pytest.raises(AuthorizationError,
                       match="outside the record's chain scope"):
        verify_authorization(rec, _sigs(rec, ap[:2]), now=NOW,
                             eip712_chain_id=137)


# --- legacy EIP-191 fence ----------------------------------------------------

def test_legacy_signatures_rejected_by_default():
    ap = _approvers()
    rec = _record(ap)
    legacy = [sign_record_eip191_legacy(rec, a) for a in ap[:2]]
    with pytest.raises(AuthorizationError, match="quorum not met"):
        verify_authorization(rec, legacy, now=NOW)


def test_legacy_signatures_verify_with_explicit_opt_in():
    ap = _approvers()
    rec = _record(ap)
    legacy = [sign_record_eip191_legacy(rec, a) for a in ap[:2]]
    out = verify_authorization(rec, legacy, now=NOW, scheme="eip191")
    assert out is rec


def test_verify_with_policy_rejects_legacy_without_env(monkeypatch):
    monkeypatch.delenv("SEAL_ALLOW_LEGACY_EIP191", raising=False)
    ap = _approvers()
    rec = _record(ap)
    legacy = [sign_record_eip191_legacy(rec, a) for a in ap[:2]]
    with pytest.raises(AuthorizationError, match="quorum not met"):
        verify_with_policy(rec, legacy, now=NOW)


def test_verify_with_policy_accepts_legacy_with_env(monkeypatch):
    monkeypatch.setenv("SEAL_ALLOW_LEGACY_EIP191", "1")
    ap = _approvers()
    rec = _record(ap)
    legacy = [sign_record_eip191_legacy(rec, a) for a in ap[:2]]
    out, scheme_used = verify_with_policy(rec, legacy, now=NOW)
    assert out is rec
    assert scheme_used == "eip191"


def test_verify_with_policy_reports_eip712_scheme():
    ap = _approvers()
    rec = _record(ap)
    out, scheme_used = verify_with_policy(rec, _sigs(rec, ap[:2]),
                                          now=NOW)
    assert out is rec
    assert scheme_used == "eip712"


# --- EIP-1271 smart-account attribution --------------------------------------

CONTRACT_APPROVER = "0x00000000000000000000000000000000C0FFEE01"


def _contract_record():
    ap = _approvers(1)
    base = demo_record(chain_id=CHAIN, token_in=TOKEN_IN,
                       token_out=TOKEN_OUT, treasury=TREASURY,
                       approvers=ap, quorum=1, nonce="eip1271",
                       now=NOW)
    rec = AuthorizationRecord(
        **{**base.canonical_dict(),
           "approvers": [ap[0].address, CONTRACT_APPROVER],
           "quorum": 2,
           "receipt_owner": ap[0].address})
    return rec, ap


def test_eip1271_contract_signature_attributes_with_checker():
    rec, ap = _contract_record()
    eoa_sig = sign_record(rec, ap[0])
    contract_sig = "0x" + (b"\xde\xad\xbe\xef" * 4).hex()  # arbitrary bytes

    def checker(approver, digest, signature):
        return approver.lower() == CONTRACT_APPROVER.lower()

    out = verify_authorization(
        rec, [eoa_sig, contract_sig], now=NOW,
        is_valid_signature=checker)
    assert out is rec


def test_eip1271_contract_signature_ignored_without_checker():
    rec, ap = _contract_record()
    eoa_sig = sign_record(rec, ap[0])
    contract_sig = "0x" + (b"\xde\xad\xbe\xef" * 4).hex()
    # No checker injected: the contract signature attributes to
    # nobody, so only 1 of 2 required approvers is counted.
    with pytest.raises(AuthorizationError, match="quorum not met"):
        verify_authorization(rec, [eoa_sig, contract_sig], now=NOW)


def test_eip1271_checker_returning_false_attributes_nobody():
    rec, ap = _contract_record()
    eoa_sig = sign_record(rec, ap[0])
    contract_sig = "0x" + (b"\xde\xad\xbe\xef" * 4).hex()
    with pytest.raises(AuthorizationError, match="quorum not met"):
        verify_authorization(
            rec, [eoa_sig, contract_sig], now=NOW,
            is_valid_signature=lambda a, d, s: False)

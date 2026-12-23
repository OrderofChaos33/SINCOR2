"""Hybrid Ed25519 + ML-DSA-65 signer (MyCo 2026-12-23 plan, step 1)."""
from __future__ import annotations

import pytest

from sincor2 import pq_hybrid as pq

needs_mldsa = pytest.mark.skipif(not pq.available(), reason="ML-DSA unavailable")


def test_available_in_this_env():
    assert pq.available() is True


@needs_mldsa
def test_sign_and_verify_roundtrip():
    s = pq.HybridSigner.generate("test-signer")
    env = s.sign(b"record-hash-bytes")
    assert env["alg"] == "Ed25519+ML-DSA-65"
    assert pq.verify(env, b"record-hash-bytes") is True
    assert pq.verify(pq.canonical_json(env), b"record-hash-bytes") is True


@needs_mldsa
def test_tampered_message_fails():
    s = pq.HybridSigner.generate()
    env = s.sign(b"original")
    assert pq.verify(env, b"tampered") is False


@needs_mldsa
def test_either_signature_missing_fails():
    s = pq.HybridSigner.generate()
    env = s.sign(b"m")
    assert pq.verify({k: v for k, v in env.items() if k != "mldsa_sig"}, b"m") is False
    assert pq.verify({k: v for k, v in env.items() if k != "ed25519_sig"}, b"m") is False


@needs_mldsa
def test_swapped_pq_key_breaks_kid():
    a = pq.HybridSigner.generate()
    b = pq.HybridSigner.generate()
    env = a.sign(b"m")
    env["mldsa_vk"] = b.mldsa_vk_hex
    assert pq.verify(env, b"m") is False


@needs_mldsa
def test_pq_signature_from_other_key_fails():
    a = pq.HybridSigner.generate()
    b = pq.HybridSigner.generate()
    env = a.sign(b"m")
    other = b.sign(b"m")
    env["mldsa_sig"] = other["mldsa_sig"]
    assert pq.verify(env, b"m") is False


def test_wrong_alg_rejected():
    assert pq.verify({"alg": "Ed25519"}, b"m") is False
    assert pq.verify("not json", b"m") is False


@needs_mldsa
def test_from_files_and_env(tmp_path, monkeypatch):
    from cryptography.hazmat.primitives import serialization

    s = pq.HybridSigner.generate("file-signer")
    pem = s._ed.private_bytes(
        serialization.Encoding.PEM,
        serialization.PrivateFormat.PKCS8,
        serialization.NoEncryption())
    ed_path = tmp_path / "ed.pem"
    ed_path.write_bytes(pem)
    ed_path.chmod(0o600)
    pq_path = tmp_path / "pq.key"
    pq_path.write_bytes(s._pq.private_bytes_raw())
    pq_path.chmod(0o600)

    loaded = pq.HybridSigner.from_files(ed_path, pq_path, "file-signer")
    assert loaded.key_id_hex == s.key_id_hex
    assert pq.verify(loaded.sign(b"x"), b"x")

    monkeypatch.setenv("SINCOR_PQ_ED25519_KEY_FILE", str(ed_path))
    monkeypatch.setenv("SINCOR_PQ_MLDSA_KEY_FILE", str(pq_path))
    assert pq.signer_from_env().key_id_hex == s.key_id_hex
    monkeypatch.delenv("SINCOR_PQ_MLDSA_KEY_FILE")
    assert pq.signer_from_env() is None


def test_bn254_circuit_spike_is_frozen():
    from pathlib import Path

    frozen = Path(__file__).resolve().parents[2] / "circuits" / "FROZEN.md"
    assert frozen.exists()
    assert "BN254" in frozen.read_text()


@needs_mldsa
def test_verify_parts_reports_each_signature():
    s = pq.HybridSigner.generate()
    env = s.sign(b"m")
    parts = pq.verify_parts(env, b"m")
    assert parts == {"kid_match": True, "ed25519": True, "mldsa": True}
    other = pq.HybridSigner.generate().sign(b"m")
    env["ed25519_sig"] = other["ed25519_sig"]
    parts = pq.verify_parts(env, b"m")
    assert parts["ed25519"] is False and parts["mldsa"] is True


@needs_mldsa
def test_partner_demo_record_verifies_and_detects_tampering():
    from sincor2 import partner_demo as pd

    rec = pd.signed_demo_record()
    assert rec["verification"]["ok"] is True
    assert rec["verification"]["ed25519"] and rec["verification"]["mldsa"]
    rec["payload"]["amount_atomic"] = 999999
    bad = pd.verify_record(rec)
    assert bad["payload_hash_ok"] is False and bad["ok"] is False

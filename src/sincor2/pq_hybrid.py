"""Hybrid post-quantum signing: Ed25519 + ML-DSA-65 (FIPS 204).

Decision source: MyCo research 2026-12-23 ("hybrid Ed25519 + ML-DSA
signing off-chain now") and the Ethereum Foundation BN254 warning of
2026-12-06. We clone audited primitives from ``pyca/cryptography`` and
build only the glue here; no new cryptography is implemented.

Design rules
------------
* Both signatures must verify. There is no "either" mode: a verifier
  that accepts one algorithm alone lets an attacker pick the weaker.
* The key id is the SHA-256 of both raw public keys, so a KYA record can
  store one 64-hex ``pq_key_hash`` and rotations are visible.
* Envelopes are canonical JSON with sorted keys. ``sign`` and ``verify``
  take bytes; callers pass ``bytes.fromhex(record_hash)`` exactly as the
  SAL-1 ``Ed25519Signer.sign_hash`` path does.
* Import of ML-DSA requires ``cryptography>=46`` with a provider that
  ships it (OpenSSL 3.5+ or AWS-LC). On older builds ``available()``
  returns False and callers keep the Ed25519-only path.
"""
from __future__ import annotations

import hashlib
import json
from pathlib import Path
from typing import Any, Dict, Optional

ALG = "Ed25519+ML-DSA-65"
ENVELOPE_VERSION = 1


def _mldsa():
    try:
        from cryptography.hazmat.primitives.asymmetric import mldsa
    except ImportError:  # pragma: no cover - older cryptography
        return None
    return mldsa


def available() -> bool:
    """True when this environment can produce ML-DSA-65 keys/signatures."""
    mldsa = _mldsa()
    if mldsa is None:
        return False
    try:
        key = mldsa.MLDSA65PrivateKey.generate()
        sig = key.sign(b"pq-probe")
        mldsa.MLDSA65PublicKey.from_public_bytes(
            key.public_key().public_bytes_raw()).verify(sig, b"pq-probe")
        return True
    except Exception:  # pragma: no cover - broken provider
        return False


def key_id(ed25519_vk: bytes, mldsa_vk: bytes) -> str:
    h = hashlib.sha256(b"SINCOR-PQ-KEYID-v1" + ed25519_vk + mldsa_vk)
    return h.hexdigest()


class HybridSigner:
    """Ed25519 + ML-DSA-65 signer. Key material never leaves this object."""

    def __init__(self, ed25519_key: Any, mldsa_key: Any, signer_id: str = "") -> None:
        from cryptography.hazmat.primitives.asymmetric import ed25519 as _ed

        mldsa = _mldsa()
        if mldsa is None:
            raise RuntimeError("cryptography with ML-DSA support is required")
        if not isinstance(ed25519_key, _ed.Ed25519PrivateKey):
            raise TypeError("HybridSigner requires an Ed25519 private key")
        if not isinstance(mldsa_key, mldsa.MLDSA65PrivateKey):
            raise TypeError("HybridSigner requires an ML-DSA-65 private key")
        self._ed = ed25519_key
        self._pq = mldsa_key
        self.signer_id = signer_id
        self._ed_vk = ed25519_key.public_key().public_bytes_raw()
        self._pq_vk = mldsa_key.public_key().public_bytes_raw()

    @classmethod
    def generate(cls, signer_id: str = "") -> "HybridSigner":
        from cryptography.hazmat.primitives.asymmetric import ed25519 as _ed

        mldsa = _mldsa()
        if mldsa is None:
            raise RuntimeError("cryptography with ML-DSA support is required")
        return cls(_ed.Ed25519PrivateKey.generate(),
                   mldsa.MLDSA65PrivateKey.generate(), signer_id)

    @classmethod
    def from_files(cls, ed25519_pem: str | Path, mldsa_raw_key: str | Path,
                   signer_id: str = "") -> "HybridSigner":
        from cryptography.hazmat.primitives import serialization

        mldsa = _mldsa()
        if mldsa is None:
            raise RuntimeError("cryptography with ML-DSA support is required")
        pem = Path(ed25519_pem).read_bytes()
        ed_key = serialization.load_pem_private_key(pem, password=None)
        # File holds the 32-byte ML-DSA seed (private_bytes_raw()).
        seed = Path(mldsa_raw_key).read_bytes()
        if len(seed) != 32:
            raise ValueError("ML-DSA-65 key file must be the 32-byte seed")
        pq_key = mldsa.MLDSA65PrivateKey.from_seed_bytes(seed)
        return cls(ed_key, pq_key, signer_id)

    @property
    def ed25519_vk_hex(self) -> str:
        return self._ed_vk.hex()

    @property
    def mldsa_vk_hex(self) -> str:
        return self._pq_vk.hex()

    @property
    def key_id_hex(self) -> str:
        """SHA-256 over both public keys: store this as KYA pq_key_hash."""
        return key_id(self._ed_vk, self._pq_vk)

    def sign(self, message: bytes) -> Dict[str, Any]:
        return {
            "alg": ALG,
            "v": ENVELOPE_VERSION,
            "kid": self.key_id_hex,
            "ed25519_vk": self._ed_vk.hex(),
            "mldsa_vk": self._pq_vk.hex(),
            "ed25519_sig": self._ed.sign(message).hex(),
            "mldsa_sig": self._pq.sign(message).hex(),
        }

    def sign_json(self, envelope: Dict[str, Any]) -> str:
        return canonical_json(envelope)


def canonical_json(obj: Dict[str, Any]) -> str:
    return json.dumps(obj, sort_keys=True, separators=(",", ":"), ensure_ascii=True)


def verify_parts(envelope: Dict[str, Any] | str, message: bytes) -> Dict[str, bool]:
    """Per-component check: payload-independent key id, Ed25519, ML-DSA."""
    out = {"kid_match": False, "ed25519": False, "mldsa": False}
    if isinstance(envelope, str):
        try:
            envelope = json.loads(envelope)
        except ValueError:
            return out
    if not isinstance(envelope, dict) or envelope.get("alg") != ALG:
        return out
    try:
        from cryptography.hazmat.primitives.asymmetric import ed25519 as _ed

        ed_vk = bytes.fromhex(envelope["ed25519_vk"])
        pq_vk = bytes.fromhex(envelope["mldsa_vk"])
        ed_sig = bytes.fromhex(envelope["ed25519_sig"])
        pq_sig = bytes.fromhex(envelope["mldsa_sig"])
    except (KeyError, ValueError, TypeError):
        return out
    out["kid_match"] = envelope.get("kid") == key_id(ed_vk, pq_vk)
    try:
        _ed.Ed25519PublicKey.from_public_bytes(ed_vk).verify(ed_sig, message)
        out["ed25519"] = True
    except Exception:
        pass
    mldsa = _mldsa()
    if mldsa is not None:
        try:
            mldsa.MLDSA65PublicKey.from_public_bytes(pq_vk).verify(pq_sig, message)
            out["mldsa"] = True
        except Exception:
            pass
    return out


def verify(envelope: Dict[str, Any] | str, message: bytes) -> bool:
    """True only if the key id matches and BOTH signatures verify."""
    parts = verify_parts(envelope, message)
    return bool(parts["kid_match"] and parts["ed25519"] and parts["mldsa"])


def signer_from_env(prefix: str = "SINCOR_PQ") -> Optional[HybridSigner]:
    """Load from ``<prefix>_ED25519_KEY_FILE`` and ``<prefix>_MLDSA_KEY_FILE``.

    Returns None when either path is unset or missing, so callers fall
    back to Ed25519-only until a hybrid key is provisioned.
    """
    import os

    ed = (os.environ.get(f"{prefix}_ED25519_KEY_FILE") or "").strip()
    pq = (os.environ.get(f"{prefix}_MLDSA_KEY_FILE") or "").strip()
    if not ed or not pq or not Path(ed).exists() or not Path(pq).exists():
        return None
    if not available():
        return None
    return HybridSigner.from_files(ed, pq, signer_id=os.environ.get(f"{prefix}_SIGNER_ID", ""))

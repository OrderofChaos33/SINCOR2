"""Partner demo: a sample signed authorization record for one paid call.

Shown on private partner pages. It is a real hybrid Ed25519 + ML-DSA-65
signature (sincor2.pq_hybrid) over a sample payload shaped like a
Blockchain IQ Signed Oracle price call wrapped by SINCOR. The key is
generated in-process and rotates on restart; the page labels it as a
demo key. No funds move and nothing here touches production keys.
"""
from __future__ import annotations

import hashlib
import secrets
import threading
import time
from typing import Any, Dict, Optional

from sincor2 import pq_hybrid

_lock = threading.Lock()
_signer: Optional[pq_hybrid.HybridSigner] = None

PROVIDER = "Blockchain IQ"
SKILL = "signed-oracle:eth-usd"
DEMO_AGENT = "kya-demo-agent-0xDEMO000000000000000000000000000000DEMO"


def demo_signer() -> pq_hybrid.HybridSigner:
    global _signer
    with _lock:
        if _signer is None:
            _signer = pq_hybrid.HybridSigner.generate("sincor-demo-key")
        return _signer


def build_payload() -> Dict[str, Any]:
    now = int(time.time())
    return {
        "type": "sincor.seal.authorization",
        "version": 1,
        "chain": "base",
        "asset": "USDC",
        "provider": PROVIDER,
        "skill": SKILL,
        "agent_kya_id": DEMO_AGENT,
        "amount_atomic": 10000,  # 0.01 USDC (6 decimals)
        "nonce": secrets.token_hex(8),
        "issued_at": now,
        "expires_at": now + 300,
        "demo": True,
        "note": "Sample record for partner review. Demo key; no funds move.",
    }


def record_hash(payload: Dict[str, Any]) -> str:
    return hashlib.sha256(pq_hybrid.canonical_json(payload).encode()).hexdigest()


def signed_demo_record() -> Dict[str, Any]:
    signer = demo_signer()
    payload = build_payload()
    rh = record_hash(payload)
    envelope = signer.sign(bytes.fromhex(rh))
    return {
        "payload": payload,
        "record_hash": rh,
        "envelope": envelope,
        "verification": verify_record({
            "payload": payload, "record_hash": rh, "envelope": envelope}),
        "public_keys": {
            "ed25519": signer.ed25519_vk_hex,
            "mldsa_65": signer.mldsa_vk_hex,
            "key_id": signer.key_id_hex,
        },
        "how_to_verify": (
            "record_hash = sha256(canonical_json(payload)); "
            "envelope.alg = Ed25519+ML-DSA-65; verify both signatures "
            "over bytes.fromhex(record_hash); envelope.kid must equal "
            "sha256('SINCOR-PQ-KEYID-v1' + ed25519_vk + mldsa_vk)."),
    }


def verify_record(record: Dict[str, Any]) -> Dict[str, bool]:
    """Re-check a posted record: payload hash, key id, Ed25519, ML-DSA."""
    try:
        payload = record["payload"]
        rh = record["record_hash"]
        env = record["envelope"]
        parts = pq_hybrid.verify_parts(env, bytes.fromhex(rh))
    except (KeyError, TypeError, ValueError):
        return {"payload_hash_ok": False, "kid_match": False,
                "ed25519": False, "mldsa": False, "ok": False}
    hash_ok = record_hash(payload) == rh
    return {
        "payload_hash_ok": hash_ok,
        "kid_match": parts["kid_match"],
        "ed25519": parts["ed25519"],
        "mldsa": parts["mldsa"],
        "ok": bool(hash_ok and parts["kid_match"] and parts["ed25519"] and parts["mldsa"]),
    }

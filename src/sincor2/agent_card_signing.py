"""Agent Card signing (A2A v1.0) — audit fix 1d, founder-specified.

The card was served UNSIGNED (the audit confirmed there was no
``signatures`` field at all). When a dedicated signing key is
configured, the v1 card is signed as a JWS (RFC 7515) over the
RFC 8785 (JCS) canonicalization of the card with the ``signatures``
field excluded and default-valued (None) fields stripped, using
ES256 with a DEDICATED P-256 keypair — never a hot wallet / treasury
key. The protected header carries ``alg``, ``kid`` and
``typ: "JOSE"``. The public key is published at
``/.well-known/jwks.json``.

Key contract (founder-specified): ``SINCOR_CARD_SIGNING_KEY_B64`` —
the value is a BASE64-ENCODED PEM (SEC1 ``EC PRIVATE KEY`` or PKCS#8
``PRIVATE KEY``; both parse through
``serialization.load_pem_private_key`` with no format branching),
loaded via ``railway variable set SINCOR_CARD_SIGNING_KEY_B64
--stdin`` so PEM newlines survive. A raw-PEM fallback
(``SINCOR_CARD_SIGNING_KEY``) is accepted. ``kid`` is the RFC 7638
JWK thumbprint unless ``SINCOR_CARD_SIGNING_KID`` overrides it.

Behavior when unconfigured (founder-decided): the card serves
unsigned exactly as before and the JWKS document is
``200 {"keys": []}`` — never a 500. A configured-but-invalid key
(wrong curve, undecodable) is a loud configuration error: the card
still serves unsigned and the JWKS stays empty rather than signing
with the wrong key or taking discovery down.

Provisioning the real key in Railway is a founder tap — this module
never generates, stores, or logs key material.
"""

from __future__ import annotations

import base64
import hashlib
import json
import logging
import math
import os
from typing import Any, Dict, Optional, Tuple

logger = logging.getLogger("sincor.agent_card_signing")

ENV_KEY_B64 = "SINCOR_CARD_SIGNING_KEY_B64"
ENV_KEY_PEM = "SINCOR_CARD_SIGNING_KEY"
ENV_KID = "SINCOR_CARD_SIGNING_KID"


class CardSigningConfigError(RuntimeError):
    """The configured signing key is unusable (wrong curve/format)."""


# ---------------------------------------------------------------------------
# RFC 8785 (JCS) canonicalization
# ---------------------------------------------------------------------------

def _jcs_string(value: str) -> str:
    """JSON string serialization per RFC 8785 (minimal escapes)."""
    out = ['"']
    for ch in value:
        code = ord(ch)
        if ch == '"':
            out.append('\\"')
        elif ch == "\\":
            out.append("\\\\")
        elif ch == "\b":
            out.append("\\b")
        elif ch == "\f":
            out.append("\\f")
        elif ch == "\n":
            out.append("\\n")
        elif ch == "\r":
            out.append("\\r")
        elif ch == "\t":
            out.append("\\t")
        elif code < 0x20:
            out.append("\\u%04x" % code)
        else:
            out.append(ch)
    out.append('"')
    return "".join(out)


def _jcs_number(value: Any) -> str:
    """Number serialization per RFC 8785 (ECMAScript Number::toString)."""
    if isinstance(value, bool):  # guarded by caller; defensive
        raise TypeError("bool is not a number")
    if isinstance(value, int):
        return str(value)
    number = float(value)
    if math.isnan(number) or math.isinf(number):
        raise ValueError("NaN/Infinity are not valid in JCS")
    if number == 0:
        return "0"
    # Python's repr is shortest-round-trip like ECMAScript's for the
    # value ranges JSON APIs carry; normalize its exponent style to
    # the ECMAScript form (no leading zeros, no '+' on positives is
    # NOT ECMAScript — ES keeps 'e+21'; Python emits 'e+21' too, but
    # zero-pads exponents to two digits, e.g. 'e-07' vs ES 'e-7').
    text = repr(number)
    if "e" in text or "E" in text:
        mantissa, _, exponent = text.lower().partition("e")
        exp = int(exponent)
        if mantissa.endswith(".0"):
            mantissa = mantissa[:-2]
        sign = "+" if exp >= 0 else "-"
        return f"{mantissa}e{sign}{abs(exp)}"
    if text.endswith(".0"):
        text = text[:-2]
    return text


def jcs_canonicalize(value: Any) -> bytes:
    """Canonical JSON bytes for ``value`` per RFC 8785."""
    if value is None:
        return b"null"
    if value is True:
        return b"true"
    if value is False:
        return b"false"
    if isinstance(value, str):
        return _jcs_string(value).encode("utf-8")
    if isinstance(value, (int, float)):
        return _jcs_number(value).encode("ascii")
    if isinstance(value, (list, tuple)):
        items = b",".join(jcs_canonicalize(item) for item in value)
        return b"[" + items + b"]"
    if isinstance(value, dict):
        parts = []
        for key in sorted(value.keys()):
            parts.append(
                _jcs_string(str(key)).encode("utf-8") + b":"
                + jcs_canonicalize(value[key]))
        return b"{" + b",".join(parts) + b"}"
    raise TypeError(f"value of type {type(value)} is not JCS-serializable")


def strip_for_signing(card: Dict[str, Any]) -> Dict[str, Any]:
    """The card payload that gets signed: ``signatures`` excluded and
    default-valued (None) fields stripped, recursively."""
    def _clean(value: Any) -> Any:
        if isinstance(value, dict):
            return {k: _clean(v) for k, v in value.items()
                    if v is not None}
        if isinstance(value, list):
            return [_clean(v) for v in value]
        return value

    payload = {k: v for k, v in card.items() if k != "signatures"}
    return _clean(payload)


def canonical_card_bytes(card: Dict[str, Any]) -> bytes:
    return jcs_canonicalize(strip_for_signing(card))


# ---------------------------------------------------------------------------
# Key loading (dedicated ES256 keypair; never a wallet/treasury key)
# ---------------------------------------------------------------------------

_KEY_CACHE: Dict[str, Any] = {"fingerprint": None, "key": None,
                              "error": None}


def _key_fingerprint() -> str:
    material = (
        os.environ.get(ENV_KEY_B64, "") + "|"
        + os.environ.get(ENV_KEY_PEM, "") + "|"
        + os.environ.get(ENV_KID, ""))
    return hashlib.sha256(material.encode()).hexdigest()


def _load_key_uncached():
    """Return (private_key, kid) or raise CardSigningConfigError."""
    from cryptography.hazmat.primitives import serialization
    from cryptography.hazmat.primitives.asymmetric import ec

    pem_bytes: Optional[bytes] = None
    b64_value = (os.environ.get(ENV_KEY_B64) or "").strip()
    if b64_value:
        try:
            pem_bytes = base64.b64decode(b64_value, validate=True)
        except Exception as err:
            raise CardSigningConfigError(
                f"{ENV_KEY_B64} is not valid base64: {err}") from err
    else:
        raw_pem = (os.environ.get(ENV_KEY_PEM) or "").strip()
        if raw_pem:
            pem_bytes = raw_pem.encode("utf-8")
    if pem_bytes is None:
        return None
    try:
        # Handles SEC1 ("EC PRIVATE KEY") and PKCS#8 ("PRIVATE KEY")
        # with no format-specific branching.
        key = serialization.load_pem_private_key(pem_bytes, password=None)
    except Exception as err:
        raise CardSigningConfigError(
            f"card signing key PEM could not be parsed: {err}") from err
    if not isinstance(key, ec.EllipticCurvePrivateKey) \
            or not isinstance(key.curve, ec.SECP256R1):
        raise CardSigningConfigError(
            "card signing key must be an EC P-256 (prime256v1) key; "
            "refusing to sign with a different curve")
    kid = (os.environ.get(ENV_KID) or "").strip() or _jwk_thumbprint(
        _public_jwk_for(key.public_key(), kid=""))
    return key, kid


def _b64u(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode("ascii")


def _public_jwk_for(public_key, *, kid: str) -> Dict[str, Any]:
    from cryptography.hazmat.primitives.asymmetric import ec

    numbers = public_key.public_numbers()
    size = (numbers.curve.key_size + 7) // 8
    return {
        "kty": "EC",
        "crv": "P-256",
        "alg": "ES256",
        "use": "sig",
        "kid": kid,
        "x": _b64u(numbers.x.to_bytes(size, "big")),
        "y": _b64u(numbers.y.to_bytes(size, "big")),
    }


def _jwk_thumbprint(jwk: Dict[str, Any]) -> str:
    """RFC 7638 thumbprint over the required JWK members."""
    required = {"crv": jwk["crv"], "kty": jwk["kty"],
                "x": jwk["x"], "y": jwk["y"]}
    return _b64u(hashlib.sha256(jcs_canonicalize(required)).digest())


def load_signing_key() -> Tuple[Any, str]:
    """(private_key, kid); (None, "") when unconfigured or invalid.

    Invalid configuration is logged as a clear error and treated as
    unconfigured — discovery never 500s over a signing-key problem.
    """
    fingerprint = _key_fingerprint()
    if _KEY_CACHE["fingerprint"] != fingerprint:
        _KEY_CACHE["fingerprint"] = fingerprint
        _KEY_CACHE["key"] = None
        _KEY_CACHE["error"] = None
        try:
            loaded = _load_key_uncached()
        except CardSigningConfigError as err:
            _KEY_CACHE["error"] = str(err)
            logger.error("agent card signing DISABLED: %s", err)
            loaded = None
        if loaded is not None:
            _KEY_CACHE["key"] = loaded
    if _KEY_CACHE["key"] is None:
        return None, ""
    return _KEY_CACHE["key"]


def signing_configured() -> bool:
    key, _kid = load_signing_key()
    return key is not None


def jwks_document() -> Dict[str, Any]:
    """The public JWKS: one EC P-256 JWK when configured, else empty."""
    key, kid = load_signing_key()
    if key is None:
        return {"keys": []}
    return {"keys": [_public_jwk_for(key.public_key(), kid=kid)]}


# ---------------------------------------------------------------------------
# Signing (RFC 7515 JWS JSON serialization, ES256)
# ---------------------------------------------------------------------------

def sign_card(card: Dict[str, Any]) -> Dict[str, Any]:
    """Return the card with a ``signatures`` entry, or unchanged when
    no signing key is configured."""
    key, kid = load_signing_key()
    if key is None:
        return card
    from cryptography.hazmat.primitives import hashes
    from cryptography.hazmat.primitives.asymmetric import ec, utils

    protected = {"alg": "ES256", "kid": kid, "typ": "JOSE"}
    protected_b64 = _b64u(jcs_canonicalize(protected))
    payload_b64 = _b64u(canonical_card_bytes(card))
    signing_input = f"{protected_b64}.{payload_b64}".encode("ascii")
    der_sig = key.sign(signing_input, ec.ECDSA(hashes.SHA256()))
    r, s = utils.decode_dss_signature(der_sig)
    size = (key.curve.key_size + 7) // 8
    raw_sig = r.to_bytes(size, "big") + s.to_bytes(size, "big")
    signed = dict(card)
    signed["signatures"] = [{
        "protected": protected_b64,
        "signature": _b64u(raw_sig),
    }]
    return signed

"""AntiVenom extension license service: signed keys, seat bindings.

Server side of the AntiVenom browser extension's paid tiers (see
~/workspace/antivenom-extension/listing/monetization-wiring.md sections
3, 4, and 6). The extension itself makes no network calls and verifies
keys locally; this module is the issuer. It signs keys, records seat
bindings, and handles rebind, email-based recovery reissue, and manual
Enterprise issue.

Key format (fixed; the extension verifier is built against exactly
this):

    key = base64url(payloadJson) + "." + base64url(signature)

where the signature is Ed25519 over the UTF-8 bytes of the payload
segment string (the base64url text itself, not the decoded JSON).
Payload JSON fields, exactly:

    {"licenseId": str, "tier": "SOLO_PRO"|"TEAM_PRO"|"ENTERPRISE_DOMAIN",
     "seats": int, "fingerprintHash": str|null, "issuedAt": int (epoch ms),
     "expiresAt": int (epoch ms), "priceVariant": str|null}

Signing key: the PEM in the ANTIVENOM_LICENSE_SIGNING_KEY_PEM
environment variable when set. When it is not set the process generates
an ephemeral keypair (dev mode) and logs a warning; keys issued in dev
mode stop verifying the moment the process restarts. No production
private key is ever committed to this repo.

Persistence: SQLite, following the app's convention (a file under the
SINCOR data dir, overridable by env). ANTIVENOM_LICENSES_DB names the
file directly when set; otherwise it is <data dir>/antivenom_licenses.db.
Tables:

    licenses  (license_id, tier, seats, price_variant, buyer_email,
               issued_at, expires_at, created_at)
    bindings  (license_id, fingerprint_hash, bound_at, active)
               -- a license with seats N holds at most N distinct
               -- active fingerprint hashes.

Seat enforcement here is binding plus expiry (the extension is
local-only; there is no live revocation), exactly as the product page
FAQ states.
"""
from __future__ import annotations

import base64
import json
import logging
import os
import sqlite3
import time
import uuid
from pathlib import Path

from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives.asymmetric.ed25519 import (
    Ed25519PrivateKey,
    Ed25519PublicKey,
)
from cryptography.hazmat.primitives.serialization import (
    Encoding,
    NoEncryption,
    PrivateFormat,
    PublicFormat,
    load_pem_private_key,
    load_pem_public_key,
)

logger = logging.getLogger("sincor2.antivenom_licenses")

TIER_SOLO_PRO = "SOLO_PRO"
TIER_TEAM_PRO = "TEAM_PRO"
TIER_ENTERPRISE = "ENTERPRISE_DOMAIN"
TIERS = (TIER_SOLO_PRO, TIER_TEAM_PRO, TIER_ENTERPRISE)

# Catalog slug -> license tier. The catalog records live in
# sincor2.store_catalog (slugs antivenom-extension-*); the ANTIVENOM
# Sentinel / Warden / Apex subscriptions are a different product and
# never map here.
CATALOG_TIERS = {
    "antivenom-extension-solo-pro": TIER_SOLO_PRO,
    "antivenom-extension-team-pro": TIER_TEAM_PRO,
    "antivenom-extension-enterprise": TIER_ENTERPRISE,
}

# Minimum seats per tier at purchase time (Team Pro: 3 device minimum).
TIER_MIN_SEATS = {TIER_SOLO_PRO: 1, TIER_TEAM_PRO: 3, TIER_ENTERPRISE: 1}

ANNUAL_MS = 365 * 24 * 3600 * 1000
MONTHLY_MS = 30 * 24 * 3600 * 1000

_PAYLOAD_FIELDS = {
    "licenseId",
    "tier",
    "seats",
    "fingerprintHash",
    "issuedAt",
    "expiresAt",
    "priceVariant",
}


class LicenseError(ValueError):
    """A license key or seat operation failed validation."""


# ---------------- signing key ----------------

_ephemeral_key: Ed25519PrivateKey | None = None
_ephemeral_warned = False


def _signing_key() -> Ed25519PrivateKey:
    """The Ed25519 signing key: env PEM when set, else ephemeral dev key."""
    global _ephemeral_key, _ephemeral_warned
    pem = (os.environ.get("ANTIVENOM_LICENSE_SIGNING_KEY_PEM") or "").strip()
    if pem:
        key = load_pem_private_key(pem.encode("utf-8"), password=None)
        if not isinstance(key, Ed25519PrivateKey):
            raise LicenseError("ANTIVENOM_LICENSE_SIGNING_KEY_PEM is not an Ed25519 key")
        return key
    if _ephemeral_key is None:
        _ephemeral_key = Ed25519PrivateKey.generate()
    if not _ephemeral_warned:
        _ephemeral_warned = True
        logger.warning(
            "[ANTIVENOM] ANTIVENOM_LICENSE_SIGNING_KEY_PEM is not set: using an "
            "ephemeral per-process signing key (dev mode). Keys issued now will "
            "not verify after a restart. Set the env var to a PEM Ed25519 "
            "private key before selling licenses."
        )
    return _ephemeral_key


def _verify_key() -> Ed25519PublicKey:
    """The public key keys are verified against.

    ANTIVENOM_LICENSE_VERIFY_KEY_PEM (a PEM public key) wins when set, so
    a verify-only process never needs the private key; otherwise the
    public half of the signing key is used.
    """
    pem = (os.environ.get("ANTIVENOM_LICENSE_VERIFY_KEY_PEM") or "").strip()
    if pem:
        key = load_pem_public_key(pem.encode("utf-8"))
        if not isinstance(key, Ed25519PublicKey):
            raise LicenseError("ANTIVENOM_LICENSE_VERIFY_KEY_PEM is not an Ed25519 key")
        return key
    return _signing_key().public_key()


def public_key_pem() -> str:
    """PEM of the verify key, for embedding in the extension build."""
    return _verify_key().public_bytes(
        Encoding.PEM, PublicFormat.SubjectPublicKeyInfo
    ).decode("utf-8")


def generate_signing_key_pem() -> str:
    """A fresh Ed25519 private key PEM. For provisioning the env var only;
    the result is never stored by this module."""
    key = Ed25519PrivateKey.generate()
    return key.private_bytes(
        Encoding.PEM, PrivateFormat.PKCS8, NoEncryption()
    ).decode("utf-8")


# ---------------- key encode / decode ----------------


def _b64url_encode(raw: bytes) -> str:
    return base64.urlsafe_b64encode(raw).rstrip(b"=").decode("ascii")


def _b64url_decode(segment: str) -> bytes:
    padding = "=" * (-len(segment) % 4)
    return base64.urlsafe_b64decode(segment + padding)


def _encode_key(payload: dict) -> str:
    payload_json = json.dumps(payload, separators=(",", ":"), ensure_ascii=False)
    segment = _b64url_encode(payload_json.encode("utf-8"))
    signature = _signing_key().sign(segment.encode("utf-8"))
    return f"{segment}.{_b64url_encode(signature)}"


def _payload(
    license_id: str,
    tier: str,
    seats: int,
    fingerprint_hash: str | None,
    issued_at_ms: int,
    expires_at_ms: int,
    price_variant: str | None,
) -> dict:
    # Field order is part of the format: keep it exactly as specified.
    return {
        "licenseId": license_id,
        "tier": tier,
        "seats": seats,
        "fingerprintHash": fingerprint_hash,
        "issuedAt": issued_at_ms,
        "expiresAt": expires_at_ms,
        "priceVariant": price_variant,
    }


def verify_license_key(key: str, *, now_ms: int | None = None) -> dict:
    """Verify a license key and return its payload.

    Checks the segment shape, the payload field set and types, the
    Ed25519 signature over the payload segment string, and expiry.
    Raises LicenseError with a plain reason on any failure.
    """
    if not isinstance(key, str) or key.count(".") != 1:
        raise LicenseError("malformed license key")
    segment, signature_segment = key.strip().split(".")
    try:
        payload = json.loads(_b64url_decode(segment).decode("utf-8"))
        signature = _b64url_decode(signature_segment)
    except Exception as exc:  # bad base64 / bad JSON / bad UTF-8
        raise LicenseError("malformed license key") from exc
    if not isinstance(payload, dict) or set(payload) != _PAYLOAD_FIELDS:
        raise LicenseError("license payload has the wrong fields")
    if not isinstance(payload["licenseId"], str) or not payload["licenseId"]:
        raise LicenseError("license payload has a bad licenseId")
    if payload["tier"] not in TIERS:
        raise LicenseError("license payload has an unknown tier")
    if not isinstance(payload["seats"], int) or payload["seats"] < 1:
        raise LicenseError("license payload has a bad seat count")
    if payload["fingerprintHash"] is not None and not isinstance(
        payload["fingerprintHash"], str
    ):
        raise LicenseError("license payload has a bad fingerprintHash")
    if payload["priceVariant"] is not None and not isinstance(payload["priceVariant"], str):
        raise LicenseError("license payload has a bad priceVariant")
    for field in ("issuedAt", "expiresAt"):
        if not isinstance(payload[field], int):
            raise LicenseError(f"license payload has a bad {field}")
    try:
        _verify_key().verify(signature, segment.encode("utf-8"))
    except InvalidSignature as exc:
        raise LicenseError("license signature does not verify") from exc
    now = int(time.time() * 1000) if now_ms is None else now_ms
    if payload["expiresAt"] <= now:
        raise LicenseError("license key has expired")
    return payload


# ---------------- persistence ----------------


def default_db_path() -> Path:
    override = (os.environ.get("ANTIVENOM_LICENSES_DB") or "").strip()
    if override:
        return Path(override)
    from sincor2.data_paths import data_dir

    return data_dir() / "antivenom_licenses.db"


class LicenseStore:
    """SQLite store for license records and seat bindings."""

    def __init__(self, path: str | Path | None = None):
        self.path = Path(path) if path is not None else default_db_path()
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with self._connect() as db:
            db.execute(
                """CREATE TABLE IF NOT EXISTS licenses (
                    license_id TEXT PRIMARY KEY,
                    tier TEXT NOT NULL,
                    seats INTEGER NOT NULL,
                    price_variant TEXT,
                    buyer_email TEXT,
                    issued_at INTEGER NOT NULL,
                    expires_at INTEGER NOT NULL,
                    created_at INTEGER NOT NULL
                )"""
            )
            db.execute(
                """CREATE TABLE IF NOT EXISTS bindings (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    license_id TEXT NOT NULL,
                    fingerprint_hash TEXT NOT NULL,
                    bound_at INTEGER NOT NULL,
                    active INTEGER NOT NULL DEFAULT 1
                )"""
            )
            db.execute(
                "CREATE INDEX IF NOT EXISTS idx_bindings_license "
                "ON bindings (license_id, active)"
            )

    def _connect(self) -> sqlite3.Connection:
        db = sqlite3.connect(self.path)
        db.row_factory = sqlite3.Row
        return db

    # -- license records --

    def record_license(self, payload: dict, buyer_email: str | None) -> None:
        with self._connect() as db:
            db.execute(
                "INSERT OR REPLACE INTO licenses (license_id, tier, seats, "
                "price_variant, buyer_email, issued_at, expires_at, created_at) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    payload["licenseId"],
                    payload["tier"],
                    payload["seats"],
                    payload["priceVariant"],
                    (buyer_email or "").strip().lower() or None,
                    payload["issuedAt"],
                    payload["expiresAt"],
                    int(time.time() * 1000),
                ),
            )

    def get_license(self, license_id: str) -> dict | None:
        with self._connect() as db:
            row = db.execute(
                "SELECT * FROM licenses WHERE license_id = ?", (license_id,)
            ).fetchone()
        return dict(row) if row else None

    def find_license_by_email(self, email: str) -> dict | None:
        """The most recently issued license recorded for a buyer email."""
        with self._connect() as db:
            row = db.execute(
                "SELECT * FROM licenses WHERE buyer_email = ? "
                "ORDER BY created_at DESC LIMIT 1",
                (email.strip().lower(),),
            ).fetchone()
        return dict(row) if row else None

    # -- seat bindings --

    def active_fingerprints(self, license_id: str) -> list[str]:
        with self._connect() as db:
            rows = db.execute(
                "SELECT DISTINCT fingerprint_hash FROM bindings "
                "WHERE license_id = ? AND active = 1",
                (license_id,),
            ).fetchall()
        return [r["fingerprint_hash"] for r in rows]

    def add_binding(self, license_id: str, fingerprint_hash: str) -> None:
        with self._connect() as db:
            db.execute(
                "INSERT INTO bindings (license_id, fingerprint_hash, bound_at, active) "
                "VALUES (?, ?, ?, 1)",
                (license_id, fingerprint_hash, int(time.time() * 1000)),
            )

    def release_binding(self, license_id: str, fingerprint_hash: str) -> bool:
        with self._connect() as db:
            cur = db.execute(
                "UPDATE bindings SET active = 0 WHERE license_id = ? "
                "AND fingerprint_hash = ? AND active = 1",
                (license_id, fingerprint_hash),
            )
        return cur.rowcount > 0


def _store(store: LicenseStore | None) -> LicenseStore:
    return store if store is not None else LicenseStore()


def _normalize_fingerprint(raw: str) -> str:
    value = (raw or "").strip().lower()
    if not value:
        raise LicenseError("a fingerprint code is required")
    if len(value) > 128:
        raise LicenseError("fingerprint code is too long")
    return value


# ---------------- issue ----------------


def issue_license(
    tier: str,
    seats: int,
    *,
    fingerprint_hash: str | None = None,
    billing_period: str = "annual",
    duration_ms: int | None = None,
    price_variant: str | None = None,
    buyer_email: str | None = None,
    store: LicenseStore | None = None,
    now_ms: int | None = None,
) -> str:
    """Issue a signed license key and record it in the store.

    Unbound by default (fingerprint_hash None): the buyer binds a seat
    on the activation page. Pass fingerprint_hash to issue a key that is
    already bound (renewals, Enterprise manual issue); that also records
    the seat binding.
    """
    if tier not in TIERS:
        raise LicenseError(f"unknown tier: {tier!r}")
    seats = int(seats)
    minimum = TIER_MIN_SEATS[tier]
    if seats < minimum:
        raise LicenseError(f"{tier} requires at least {minimum} seat(s)")
    now = int(time.time() * 1000) if now_ms is None else now_ms
    if duration_ms is None:
        duration_ms = MONTHLY_MS if billing_period == "monthly" else ANNUAL_MS
    payload = _payload(
        license_id="AVL-" + uuid.uuid4().hex[:16].upper(),
        tier=tier,
        seats=seats,
        fingerprint_hash=(
            _normalize_fingerprint(fingerprint_hash) if fingerprint_hash else None
        ),
        issued_at_ms=now,
        expires_at_ms=now + int(duration_ms),
        price_variant=price_variant,
    )
    store = _store(store)
    store.record_license(payload, buyer_email)
    if payload["fingerprintHash"]:
        store.add_binding(payload["licenseId"], payload["fingerprintHash"])
    return _encode_key(payload)


def issue_enterprise_license(
    seats: int,
    *,
    fingerprint_hash: str | None = None,
    duration_ms: int | None = None,
    buyer_email: str | None = None,
    store: LicenseStore | None = None,
) -> str:
    """Manual Enterprise issue (agreement sales are handled by a human).

    Enterprise is sold under an annual agreement, so the default term
    is one year; pass duration_ms to match a different agreement term.
    """
    return issue_license(
        TIER_ENTERPRISE,
        seats,
        fingerprint_hash=fingerprint_hash,
        duration_ms=duration_ms if duration_ms is not None else ANNUAL_MS,
        buyer_email=buyer_email,
        store=store,
    )


# ---------------- seat binding / rebind / recovery ----------------


def bind_seat(
    key: str,
    fingerprint_hash: str,
    *,
    store: LicenseStore | None = None,
    now_ms: int | None = None,
) -> str:
    """Bind one seat of the license in `key` to a fingerprint hash.

    Verifies the presented key first. Returns a new signed key whose
    payload carries the fingerprint hash (the bound key the buyer pastes
    into the extension). Re-presenting a key already bound to the same
    fingerprint returns a bound key for that fingerprint without using
    another seat. Raises LicenseError when every seat is taken.
    """
    payload = verify_license_key(key, now_ms=now_ms)
    fingerprint = _normalize_fingerprint(fingerprint_hash)
    store = _store(store)
    license_id = payload["licenseId"]
    bound = store.active_fingerprints(license_id)
    if fingerprint not in bound:
        if len(bound) >= payload["seats"]:
            raise LicenseError(
                f"all {payload['seats']} seat(s) on this license are already bound"
            )
        store.add_binding(license_id, fingerprint)
    bound_payload = _payload(
        license_id=license_id,
        tier=payload["tier"],
        seats=payload["seats"],
        fingerprint_hash=fingerprint,
        issued_at_ms=payload["issuedAt"],
        expires_at_ms=payload["expiresAt"],
        price_variant=payload["priceVariant"],
    )
    return _encode_key(bound_payload)


def rebind_seat(
    key: str,
    new_fingerprint_hash: str,
    *,
    old_fingerprint_hash: str | None = None,
    store: LicenseStore | None = None,
    now_ms: int | None = None,
) -> str:
    """Move a seat to a new fingerprint: release the old binding, bind the new.

    The old binding defaults to the fingerprint carried in the presented
    key; pass old_fingerprint_hash when the presented key is the unbound
    original. Returns the new bound key. The released fingerprint can no
    longer claim the seat (a later bind attempt competes for the freed
    seat count like any other).
    """
    payload = verify_license_key(key, now_ms=now_ms)
    store = _store(store)
    license_id = payload["licenseId"]
    old = old_fingerprint_hash or payload["fingerprintHash"]
    if old:
        store.release_binding(license_id, _normalize_fingerprint(old))
    return bind_seat(key, new_fingerprint_hash, store=store, now_ms=now_ms)


def recovery_reissue(
    email: str,
    *,
    store: LicenseStore | None = None,
    now_ms: int | None = None,
) -> str:
    """Email-based recovery: reissue the buyer's license as a fresh key.

    Looks up the most recent license recorded for the purchase email and
    returns a new unbound key with the same licenseId, tier, seats, and
    expiry. Existing seat bindings stay recorded against the licenseId,
    so a recovered key does not mint extra seats; the buyer re-binds (or
    re-pastes) from the activation page. Raises LicenseError when no
    license is on record for the email.
    """
    store = _store(store)
    record = store.find_license_by_email(email or "")
    if record is None:
        raise LicenseError("no license is on record for that email")
    now = int(time.time() * 1000) if now_ms is None else now_ms
    if record["expires_at"] <= now:
        raise LicenseError("the license on record for that email has expired")
    payload = _payload(
        license_id=record["license_id"],
        tier=record["tier"],
        seats=record["seats"],
        fingerprint_hash=None,
        issued_at_ms=now,
        expires_at_ms=record["expires_at"],
        price_variant=record["price_variant"],
    )
    return _encode_key(payload)


# ---------------- PayPal completion integration ----------------


def tier_for_catalog_product(product: dict) -> str | None:
    """The license tier a store catalog record maps to, or None.

    Only the AntiVenom Extension records map; everything else in the
    catalog (including the ANTIVENOM Sentinel / Warden / Apex
    subscription options inside the VENOM record) returns None.
    """
    if not isinstance(product, dict):
        return None
    tier = product.get("license_tier")
    if tier in TIERS:
        return tier
    return CATALOG_TIERS.get(product.get("slug") or "")


def issue_license_for_completed_order(
    product: dict,
    *,
    quantity: int = 1,
    billing_period: str = "annual",
    price_variant: str | None = None,
    buyer_email: str | None = None,
    store: LicenseStore | None = None,
) -> str | None:
    """Issue the unbound license key for a confirmed AntiVenom purchase.

    This is the function the PayPal checkout completion path calls once
    a capture is confirmed: tier comes from the catalog record, seats
    from the purchased quantity, expiry is one year out for annual
    billing or one month out for monthly billing, and price_variant
    carries the checkout cohort when the order recorded one (else
    None). Returns None for any catalog product that is not an
    AntiVenom Extension item, so the completion path can call it
    unconditionally.
    """
    tier = tier_for_catalog_product(product)
    if tier is None:
        return None
    return issue_license(
        tier,
        int(quantity),
        billing_period=billing_period,
        price_variant=price_variant,
        buyer_email=buyer_email,
        store=store,
    )

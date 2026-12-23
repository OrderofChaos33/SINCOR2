"""B2B billing gate: profile, Iowa Form 31-014 exemption, tax totals, ledger.

One service — ``calculate_totals(profile_id, subtotal_cents)`` — is the only
place tax is computed. Stripe, PayPal and x402 must call it; none of them may
invent a rate.

Rules:
- Iowa taxable buyers: 6% state plus the local option rate for their ZIP
  (TaxJar when TAXJAR_API_KEY is set, otherwise SINCOR_IA_LOCAL_RATE).
- Iowa commercial enterprises with a signed Form 31-014 on file: 0% until
  the certificate expires (three years from signing).
- Buyers outside Iowa: 0% until SINCOR crosses that state's economic nexus.

The tax ID on the certificate is encrypted at rest with Fernet. Set
``SINCOR_TAX_ID_KEY`` to a urlsafe base64 32-byte key; generate one with
``python -m sincor2.billing_tax keygen``. Alternatively set
``SINCOR_TAX_ID_KEY_FILE`` to a path on the persistent volume and the first
worker creates the key there (0600) and reuses it afterwards. Without either,
exemption certificates are refused rather than stored in plaintext.

Database: SQLite at SINCOR_BILLING_DB (default data/billing.db).
"""
from __future__ import annotations

import os
import sqlite3
import threading
import uuid
from datetime import datetime, timedelta, timezone
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP
from pathlib import Path
from typing import Any, Optional

import httpx

from sincor2.data_paths import data_dir

STATE_RATE = Decimal("0.06")
CERTIFICATE_YEARS = 3
ATTESTATION_VERSION = "IA-31-014-v1"

ATTESTATION_TEXT = (
    "Under penalty of perjury, I swear or affirm that the information on this "
    "certificate is true and correct, that I am authorized to execute this "
    "certificate on behalf of the purchaser, and that the software/SaaS "
    "purchased is for exclusive business use by a qualifying commercial "
    "enterprise under Iowa Code § 423.3(104)."
)

TAX_STATUSES = ("taxable", "exempt_pending", "exempt_verified", "out_of_state_zero")
BUSINESS_TYPES = ("Corporation", "LLC", "Partnership", "Sole_Proprietor", "Financial_Institution", "Other")
TAX_ID_TYPES = ("FEIN", "SSN", "IA_PERMIT")

_SCHEMA = """
CREATE TABLE IF NOT EXISTS billing_profiles (
    id                  TEXT PRIMARY KEY,
    account_id          TEXT UNIQUE,
    email               TEXT NOT NULL,
    legal_business_name TEXT NOT NULL,
    street_address      TEXT NOT NULL,
    city                TEXT NOT NULL,
    state               TEXT NOT NULL,
    postal_code         TEXT NOT NULL,
    country             TEXT NOT NULL DEFAULT 'US',
    tax_status          TEXT NOT NULL DEFAULT 'taxable',
    active_exemption_id TEXT,
    created_at          TEXT NOT NULL,
    updated_at          TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS tax_exemption_certificates (
    id                      TEXT PRIMARY KEY,
    account_id              TEXT,
    profile_id              TEXT NOT NULL,
    jurisdiction            TEXT NOT NULL DEFAULT 'IA',
    purchaser_legal_name    TEXT NOT NULL,
    purchaser_dba           TEXT,
    purchaser_address       TEXT NOT NULL,
    tax_id_type             TEXT NOT NULL,
    tax_id_encrypted        TEXT NOT NULL,
    tax_id_last4            TEXT NOT NULL,
    business_type           TEXT NOT NULL,
    exemption_reason        TEXT NOT NULL,
    product_description     TEXT NOT NULL,
    certificate_scope       TEXT NOT NULL,
    authorized_signer_name  TEXT NOT NULL,
    authorized_signer_title TEXT NOT NULL,
    attestation_accepted    INTEGER NOT NULL,
    attestation_text_version TEXT NOT NULL,
    signed_at               TEXT NOT NULL,
    signer_ip_address       TEXT NOT NULL,
    expires_at              TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS order_tax_ledger (
    order_id                TEXT PRIMARY KEY,
    account_id              TEXT,
    email                   TEXT,
    payment_rail            TEXT NOT NULL,
    external_transaction_id TEXT,
    subtotal_cents          INTEGER NOT NULL,
    tax_cents               INTEGER NOT NULL,
    total_cents             INTEGER NOT NULL,
    tax_jurisdiction        TEXT NOT NULL,
    applied_exemption_id    TEXT,
    created_at              TEXT NOT NULL
);
"""


class BillingError(Exception):
    """Base class for billing gate errors."""


class TaxIdKeyMissing(BillingError):
    """Raised when a certificate arrives but no encryption key is configured."""


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z")


def _db_path() -> Path:
    return Path(os.environ.get("SINCOR_BILLING_DB") or data_dir() / "billing.db")


_lock = threading.Lock()
_rate_cache: dict[str, Decimal] = {}


def _conn() -> sqlite3.Connection:
    path = _db_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(path, timeout=15)
    conn.row_factory = sqlite3.Row
    return conn


def init_db() -> None:
    with _lock, _conn() as conn:
        conn.executescript(_SCHEMA)


init_db()


# --- encryption -------------------------------------------------------------

def _fernet():
    key = (os.environ.get("SINCOR_TAX_ID_KEY") or "").strip()
    if not key:
        key_file = (os.environ.get("SINCOR_TAX_ID_KEY_FILE") or "").strip()
        if key_file:
            key = _read_or_create_key_file(key_file)
    if not key:
        raise TaxIdKeyMissing(
            "SINCOR_TAX_ID_KEY is not set; refusing to store a tax ID in plaintext"
        )
    from cryptography.fernet import Fernet

    try:
        return Fernet(key.encode("ascii"))
    except Exception as exc:  # invalid key material
        raise BillingError("SINCOR_TAX_ID_KEY is not a valid Fernet key") from exc


def _read_or_create_key_file(path: str) -> str:
    """Return the Fernet key stored at ``path``, creating it on first use."""
    from cryptography.fernet import Fernet

    target = Path(path).expanduser()
    try:
        existing = target.read_text(encoding="ascii").strip()
    except FileNotFoundError:
        existing = ""
    if existing:
        return existing
    key = Fernet.generate_key().decode("ascii")
    target.parent.mkdir(parents=True, exist_ok=True)
    try:
        fd = os.open(str(target), os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    except FileExistsError:
        # Another worker won the race; read the key it wrote.
        return target.read_text(encoding="ascii").strip()
    with os.fdopen(fd, "w", encoding="ascii") as fh:
        fh.write(key + "\n")
    return key


def encrypt_tax_id(value: str) -> tuple[str, str]:
    cleaned = "".join(ch for ch in (value or "") if ch.isalnum())
    if len(cleaned) < 4:
        raise BillingError("tax id number is too short")
    token = _fernet().encrypt(cleaned.encode("utf-8")).decode("ascii")
    return token, cleaned[-4:]


def decrypt_tax_id(token: str) -> str:
    return _fernet().decrypt(token.encode("ascii")).decode("utf-8")


# --- profiles ---------------------------------------------------------------

def _profile_from_row(row: sqlite3.Row) -> dict[str, Any]:
    return dict(row)


def save_profile(
    *,
    email: str,
    legal_business_name: str,
    street_address: str,
    city: str,
    state: str,
    postal_code: str,
    country: str = "US",
    account_id: Optional[str] = None,
    profile_id: Optional[str] = None,
) -> dict[str, Any]:
    email = (email or "").strip().lower()
    name = (legal_business_name or "").strip()
    street = (street_address or "").strip()
    city = (city or "").strip()
    state = (state or "").strip().upper()
    postal = (postal_code or "").strip()
    country = (country or "US").strip().upper()

    if "@" not in email or "." not in email.split("@")[-1]:
        raise BillingError("a valid email is required")
    if len(name) < 2:
        raise BillingError("legal business name is required")
    if len(street) < 4:
        raise BillingError("street address is required")
    if not city:
        raise BillingError("city is required")
    if len(state) != 2 or not state.isalpha():
        raise BillingError("state must be a two-letter code")
    if country == "US" and not (len(postal) == 5 and postal.isdigit()):
        raise BillingError("a five-digit ZIP code is required")

    status = "out_of_state_zero" if state != "IA" else "taxable"
    now = _now()
    pid = profile_id or f"bp_{uuid.uuid4().hex[:16]}"
    with _lock, _conn() as conn:
        existing = conn.execute("SELECT * FROM billing_profiles WHERE id = ?", (pid,)).fetchone()
        if existing:
            conn.execute(
                "UPDATE billing_profiles SET email=?, legal_business_name=?, street_address=?, "
                "city=?, state=?, postal_code=?, country=?, updated_at=? WHERE id=?",
                (email, name, street, city, state, postal, country, now, pid),
            )
            # A new address can change the status; keep an active exemption only
            # if the buyer is still in Iowa.
            if state != "IA":
                conn.execute(
                    "UPDATE billing_profiles SET tax_status='out_of_state_zero', active_exemption_id=NULL WHERE id=?",
                    (pid,),
                )
        else:
            conn.execute(
                "INSERT INTO billing_profiles (id, account_id, email, legal_business_name, "
                "street_address, city, state, postal_code, country, tax_status, created_at, updated_at) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (pid, account_id, email, name, street, city, state, postal, country, status, now, now),
            )
    return get_profile(pid)  # type: ignore[return-value]


def get_profile(profile_id: str) -> Optional[dict[str, Any]]:
    with _conn() as conn:
        row = conn.execute("SELECT * FROM billing_profiles WHERE id = ?", (profile_id,)).fetchone()
    return _profile_from_row(row) if row else None


def get_profile_by_account(account_id: str) -> Optional[dict[str, Any]]:
    with _conn() as conn:
        row = conn.execute("SELECT * FROM billing_profiles WHERE account_id = ?", (account_id,)).fetchone()
    return _profile_from_row(row) if row else None


# --- certificates -----------------------------------------------------------

def save_certificate(
    profile_id: str,
    *,
    purchaser_legal_name: str,
    purchaser_address: str,
    tax_id_type: str,
    tax_id_number: str,
    business_type: str,
    product_description: str,
    certificate_scope: str,
    authorized_signer_name: str,
    authorized_signer_title: str,
    attestation_accepted: bool,
    signer_ip_address: str,
    purchaser_dba: str = "",
) -> dict[str, Any]:
    profile = get_profile(profile_id)
    if not profile:
        raise BillingError("billing profile not found")
    if profile["state"] != "IA":
        raise BillingError("the Iowa commercial-enterprise exemption applies to Iowa buyers only")
    if not attestation_accepted:
        raise BillingError("the attestation must be accepted")
    if tax_id_type not in TAX_ID_TYPES:
        raise BillingError("tax id type must be FEIN, SSN, or IA_PERMIT")
    if business_type not in BUSINESS_TYPES:
        raise BillingError("unknown business type")
    if certificate_scope not in ("single_purchase", "blanket"):
        raise BillingError("certificate scope must be single_purchase or blanket")
    for field, value in (
        ("purchaser legal name", purchaser_legal_name),
        ("purchaser address", purchaser_address),
        ("product description", product_description),
        ("authorized signer name", authorized_signer_name),
        ("authorized signer title", authorized_signer_title),
    ):
        if not (value or "").strip():
            raise BillingError(f"{field} is required")

    encrypted, last4 = encrypt_tax_id(tax_id_number)
    now = _now()
    expires = (datetime.now(timezone.utc) + timedelta(days=365 * CERTIFICATE_YEARS)).isoformat(
        timespec="seconds"
    ).replace("+00:00", "Z")
    cid = f"tx_{uuid.uuid4().hex[:16]}"
    with _lock, _conn() as conn:
        conn.execute(
            "INSERT INTO tax_exemption_certificates (id, account_id, profile_id, jurisdiction, "
            "purchaser_legal_name, purchaser_dba, purchaser_address, tax_id_type, tax_id_encrypted, "
            "tax_id_last4, business_type, exemption_reason, product_description, certificate_scope, "
            "authorized_signer_name, authorized_signer_title, attestation_accepted, "
            "attestation_text_version, signed_at, signer_ip_address, expires_at) "
            "VALUES (?, ?, ?, 'IA', ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 1, ?, ?, ?, ?)",
            (
                cid,
                profile.get("account_id"),
                profile_id,
                purchaser_legal_name.strip(),
                (purchaser_dba or "").strip() or None,
                purchaser_address.strip(),
                tax_id_type,
                encrypted,
                last4,
                business_type,
                "Commercial Enterprise - Software/SaaS for Exclusive Business Use",
                product_description.strip(),
                certificate_scope,
                authorized_signer_name.strip(),
                authorized_signer_title.strip(),
                ATTESTATION_VERSION,
                now,
                signer_ip_address or "unknown",
                expires,
            ),
        )
        conn.execute(
            "UPDATE billing_profiles SET tax_status='exempt_verified', active_exemption_id=?, "
            "updated_at=? WHERE id=?",
            (cid, now, profile_id),
        )
    return get_certificate(cid)  # type: ignore[return-value]


def get_certificate(certificate_id: str) -> Optional[dict[str, Any]]:
    with _conn() as conn:
        row = conn.execute(
            "SELECT * FROM tax_exemption_certificates WHERE id = ?", (certificate_id,)
        ).fetchone()
    if not row:
        return None
    data = dict(row)
    data.pop("tax_id_encrypted", None)
    return data


def active_certificate(profile: dict[str, Any]) -> Optional[dict[str, Any]]:
    cid = profile.get("active_exemption_id")
    if not cid:
        return None
    cert = get_certificate(cid)
    if not cert:
        return None
    if cert["expires_at"] <= _now():
        return None
    return cert


# --- tax calculation --------------------------------------------------------

def _local_rate(postal_code: str) -> Decimal:
    """Local option portion for an Iowa ZIP: TaxJar if configured, else env."""
    zip_code = (postal_code or "")[:5]
    if zip_code in _rate_cache:
        return _rate_cache[zip_code]

    key = (os.environ.get("TAXJAR_API_KEY") or "").strip()
    if key and len(zip_code) == 5 and zip_code.isdigit():
        try:
            response = httpx.get(
                f"https://api.taxjar.com/v2/rates/{zip_code}",
                headers={"Authorization": f"Bearer {key}"},
                timeout=5.0,
            )
            if response.status_code == 200:
                payload = response.json().get("rate") or {}
                combined = Decimal(str(payload.get("combined_rate", "0")))
                state = Decimal(str(payload.get("state_rate", STATE_RATE)))
                local = max(Decimal("0"), min(combined - state, Decimal("0.01")))
                _rate_cache[zip_code] = local
                return local
        except Exception:
            pass  # fall through to the configured rate

    raw = (os.environ.get("SINCOR_IA_LOCAL_RATE") or "0.01").strip() or "0.01"
    try:
        local = Decimal(raw)
    except InvalidOperation:
        local = Decimal("0.01")
    local = max(Decimal("0"), min(local, Decimal("0.01")))
    _rate_cache[zip_code] = local
    return local


def tax_status(profile: dict[str, Any]) -> str:
    if active_certificate(profile):
        return "exempt_verified"
    if profile["state"] != "IA":
        return "out_of_state_zero"
    return "taxable"


def tax_enabled() -> bool:
    """False until the Iowa permit is active; no tax is charged before that."""
    return (os.environ.get("SINCOR_TAX_ENABLED") or "false").strip().lower() in (
        "1",
        "true",
        "yes",
    )


def checkout_note() -> str:
    if not tax_enabled():
        return (
            "Iowa sales tax registration is in progress; no tax is charged on this order yet. "
            "Business buyers can still submit a Form 31-014 exemption certificate."
        )
    return (
        "Iowa sales tax (6% state plus the local option rate for your ZIP) is added to taxable orders. "
        "Business buyers with a valid Form 31-014 exemption certificate pay no tax."
    )


SKU_TAXABILITY: dict[str, str] = {
    # Iowa: professional/website/security services are generally not taxable.
    "credentialing_launch": "service",
    "chroma_compliance": "service",
    "sadas_execution": "service",
    "webbuilder_site": "service",
    "venom_pilot": "service",
    "venom_review": "service",
    # Digital goods and SaaS subscriptions are taxable at the Iowa rate.
    "digital_bi_template_pack": "digital",
    "digital_ai_agent_bundle": "digital",
    "digital_growth_forecast": "digital",
    "starter": "saas",
    "professional": "saas",
    "enterprise": "saas",
}


def taxability_for(sku: Optional[str]) -> str:
    """Classify a SKU; unknown SKUs stay taxable (fail conservative)."""
    return SKU_TAXABILITY.get((sku or "").strip(), "taxable")


def calculate_totals(
    profile_id: str, subtotal_cents: int, sku: Optional[str] = None
) -> dict[str, Any]:
    """The single source of tax truth for every rail."""
    profile = get_profile(profile_id)
    if not profile:
        raise BillingError("billing profile not found")
    subtotal = int(subtotal_cents)
    if subtotal < 0:
        raise BillingError("subtotal cannot be negative")

    status = tax_status(profile)
    cert = active_certificate(profile) if status == "exempt_verified" else None
    taxability = taxability_for(sku)

    rate = Decimal("0")
    jurisdiction = "OUT_OF_STATE"
    if status == "taxable" and tax_enabled() and taxability != "service":
        rate = STATE_RATE + _local_rate(profile["postal_code"])
        jurisdiction = "IA"
    elif status == "taxable" and taxability == "service":
        # No tax is due on services; keep the Iowa jurisdiction on the record
        # so the ledger still shows where the sale was sourced.
        jurisdiction = "IA"

    tax = int((Decimal(subtotal) * rate).quantize(Decimal("1"), rounding=ROUND_HALF_UP))
    return {
        "profile_id": profile_id,
        "subtotal_cents": subtotal,
        "tax_cents": tax,
        "total_cents": subtotal + tax,
        "tax_rate": str(rate),
        "tax_status": status,
        "taxability": taxability,
        "sku": sku,
        "tax_enabled": tax_enabled(),
        "jurisdiction": jurisdiction,
        "exemption_id": cert["id"] if cert else None,
    }


# --- ledger -----------------------------------------------------------------

def record_order(
    *,
    order_id: str,
    payment_rail: str,
    subtotal_cents: int,
    tax_cents: int,
    total_cents: int,
    tax_jurisdiction: str,
    external_transaction_id: Optional[str] = None,
    email: Optional[str] = None,
    account_id: Optional[str] = None,
    applied_exemption_id: Optional[str] = None,
) -> bool:
    """Append one immutable order record. Returns True only on first write."""
    if payment_rail not in ("stripe", "paypal", "x402"):
        raise BillingError("payment rail must be stripe, paypal, or x402")
    with _lock, _conn() as conn:
        cursor = conn.execute(
            "INSERT OR IGNORE INTO order_tax_ledger (order_id, account_id, email, payment_rail, "
            "external_transaction_id, subtotal_cents, tax_cents, total_cents, tax_jurisdiction, "
            "applied_exemption_id, created_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (
                order_id,
                account_id,
                email,
                payment_rail,
                external_transaction_id,
                int(subtotal_cents),
                int(tax_cents),
                int(total_cents),
                tax_jurisdiction,
                applied_exemption_id,
                _now(),
            ),
        )
        return cursor.rowcount == 1


def ledger_entry(order_id: str) -> Optional[dict[str, Any]]:
    with _conn() as conn:
        row = conn.execute("SELECT * FROM order_tax_ledger WHERE order_id = ?", (order_id,)).fetchone()
    return dict(row) if row else None


def keygen() -> str:
    from cryptography.fernet import Fernet

    return Fernet.generate_key().decode("ascii")


if __name__ == "__main__":
    import sys

    if len(sys.argv) == 2 and sys.argv[1] == "keygen":
        print(keygen())
    else:
        print("usage: python -m sincor2.billing_tax keygen")

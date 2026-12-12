"""Billing gate: profile, Iowa 31-014 exemption, ZIP tax, immutable ledger."""
from __future__ import annotations

import os
import stat

import pytest

from sincor2 import billing_tax


@pytest.fixture
def db(tmp_path, monkeypatch):
    monkeypatch.setenv("SINCOR_BILLING_DB", str(tmp_path / "billing.db"))
    monkeypatch.setenv("SINCOR_TAX_ID_KEY", billing_tax.keygen())
    monkeypatch.setenv("SINCOR_IA_LOCAL_RATE", "0.01")
    monkeypatch.setenv("SINCOR_TAX_ENABLED", "true")
    monkeypatch.delenv("TAXJAR_API_KEY", raising=False)
    billing_tax._rate_cache.clear()
    billing_tax.init_db()
    yield billing_tax
    billing_tax._rate_cache.clear()


def _profile(db, **overrides):
    data = dict(
        email="buyer@example.com",
        legal_business_name="Clinton Dental LLC",
        street_address="100 Main St",
        city="Clinton",
        state="IA",
        postal_code="52732",
    )
    data.update(overrides)
    return db.save_profile(**data)


def _certificate(db, profile_id, **overrides):
    data = dict(
        purchaser_legal_name="Clinton Dental LLC",
        purchaser_address="100 Main St, Clinton, IA 52732",
        tax_id_type="FEIN",
        tax_id_number="12-3456789",
        business_type="LLC",
        product_description="Enterprise Software License / SaaS",
        certificate_scope="blanket",
        authorized_signer_name="Court Jansma",
        authorized_signer_title="Owner",
        attestation_accepted=True,
        signer_ip_address="127.0.0.1",
    )
    data.update(overrides)
    return db.save_certificate(profile_id, **data)


def test_iowa_profile_is_taxable_at_seven_percent(db):
    profile = _profile(db)
    assert profile["tax_status"] == "taxable"
    totals = db.calculate_totals(profile["id"], 49700)
    assert totals["tax_status"] == "taxable"
    assert totals["jurisdiction"] == "IA"
    assert totals["tax_cents"] == 3479
    assert totals["total_cents"] == 53179


def test_local_rate_zero_gives_six_percent(db, monkeypatch):
    monkeypatch.setenv("SINCOR_IA_LOCAL_RATE", "0")
    profile = _profile(db)
    totals = db.calculate_totals(profile["id"], 49700)
    assert totals["tax_cents"] == 2982


def test_out_of_state_is_zero_until_nexus(db):
    profile = _profile(db, state="TX", city="Austin", postal_code="78701")
    assert profile["tax_status"] == "out_of_state_zero"
    totals = db.calculate_totals(profile["id"], 49700)
    assert totals["tax_cents"] == 0
    assert totals["jurisdiction"] == "OUT_OF_STATE"


def test_certificate_marks_profile_exempt_and_zeroes_tax(db):
    profile = _profile(db)
    cert = _certificate(db, profile["id"])
    refreshed = db.get_profile(profile["id"])
    assert refreshed["tax_status"] == "exempt_verified"
    assert refreshed["active_exemption_id"] == cert["id"]

    totals = db.calculate_totals(profile["id"], 49700)
    assert totals["tax_status"] == "exempt_verified"
    assert totals["tax_cents"] == 0
    assert totals["total_cents"] == 49700
    assert totals["exemption_id"] == cert["id"]


def test_tax_id_is_encrypted_at_rest(db):
    profile = _profile(db)
    cert = _certificate(db, profile["id"])
    with db._conn() as conn:
        row = conn.execute(
            "SELECT tax_id_encrypted, tax_id_last4 FROM tax_exemption_certificates WHERE id=?",
            (cert["id"],),
        ).fetchone()
    assert row["tax_id_last4"] == "6789"
    assert "123456789" not in row["tax_id_encrypted"]
    assert db.decrypt_tax_id(row["tax_id_encrypted"]) == "123456789"
    assert "tax_id_encrypted" not in cert


def test_certificate_requires_attestation(db):
    profile = _profile(db)
    with pytest.raises(db.BillingError):
        _certificate(db, profile["id"], attestation_accepted=False)
    assert db.get_profile(profile["id"])["tax_status"] == "taxable"


def test_certificate_refused_without_encryption_key(db, monkeypatch):
    profile = _profile(db)
    monkeypatch.delenv("SINCOR_TAX_ID_KEY", raising=False)
    with pytest.raises(db.TaxIdKeyMissing):
        _certificate(db, profile["id"])


def test_key_file_is_created_on_first_use(db, tmp_path, monkeypatch):
    profile = _profile(db)
    key_path = tmp_path / "secrets" / "tax_id.key"
    monkeypatch.delenv("SINCOR_TAX_ID_KEY", raising=False)
    monkeypatch.setenv("SINCOR_TAX_ID_KEY_FILE", str(key_path))

    cert = _certificate(db, profile["id"])
    assert key_path.exists()
    assert stat.S_IMODE(os.stat(key_path).st_mode) == 0o600

    stored = db.get_certificate(cert["id"])
    with db._conn() as conn:
        row = conn.execute(
            "SELECT tax_id_encrypted FROM tax_exemption_certificates WHERE id=?",
            (cert["id"],),
        ).fetchone()
    # A second call re-reads the same file, so the ciphertext still decrypts.
    assert db.decrypt_tax_id(row["tax_id_encrypted"]) == "123456789"


def test_env_key_wins_over_key_file(db, tmp_path, monkeypatch):
    profile = _profile(db)
    key_path = tmp_path / "tax_id.key"
    monkeypatch.setenv("SINCOR_TAX_ID_KEY_FILE", str(key_path))
    _certificate(db, profile["id"])
    assert not key_path.exists()


def test_expired_certificate_falls_back_to_taxable(db):
    profile = _profile(db)
    cert = _certificate(db, profile["id"])
    with db._conn() as conn:
        conn.execute(
            "UPDATE tax_exemption_certificates SET expires_at='2000-01-01T00:00:00Z' WHERE id=?",
            (cert["id"],),
        )
    totals = db.calculate_totals(profile["id"], 49700)
    assert totals["tax_status"] == "taxable"
    assert totals["tax_cents"] == 3479


def test_out_of_state_buyer_cannot_claim_iowa_exemption(db):
    profile = _profile(db, state="TX", city="Austin", postal_code="78701")
    with pytest.raises(db.BillingError):
        _certificate(db, profile["id"])


def test_profile_validation(db):
    with pytest.raises(db.BillingError):
        db.save_profile(email="nope", legal_business_name="X", street_address="1 Main",
                        city="Clinton", state="IA", postal_code="52732")
    with pytest.raises(db.BillingError):
        db.save_profile(email="a@b.co", legal_business_name="X", street_address="1 Main",
                        city="Clinton", state="IOWA", postal_code="52732")
    with pytest.raises(db.BillingError):
        db.save_profile(email="a@b.co", legal_business_name="X", street_address="1 Main",
                        city="Clinton", state="IA", postal_code="5273")


def test_ledger_write_is_idempotent(db):
    profile = _profile(db)
    totals = db.calculate_totals(profile["id"], 49700)
    kwargs = dict(
        order_id="PAYPAL-1",
        payment_rail="paypal",
        external_transaction_id="CAP-1",
        subtotal_cents=totals["subtotal_cents"],
        tax_cents=totals["tax_cents"],
        total_cents=totals["total_cents"],
        tax_jurisdiction=totals["jurisdiction"],
        email=profile["email"],
        applied_exemption_id=totals["exemption_id"],
    )
    assert db.record_order(**kwargs) is True
    assert db.record_order(**kwargs) is False
    row = db.ledger_entry("PAYPAL-1")
    assert row["tax_cents"] == 3479
    assert row["total_cents"] == 53179
    assert row["payment_rail"] == "paypal"


def test_tax_disabled_charges_zero(db, monkeypatch):
    monkeypatch.setenv("SINCOR_TAX_ENABLED", "false")
    profile = _profile(db)
    totals = db.calculate_totals(profile["id"], 49700)
    assert totals["tax_enabled"] is False
    assert totals["tax_cents"] == 0
    assert totals["total_cents"] == 49700

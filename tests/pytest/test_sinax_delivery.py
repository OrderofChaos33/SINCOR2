"""P14 — SINAX delivery wiring: confirmed payment -> delivery package.

Covers src/sincor2/sinax/delivery.py — the wiring the SKU unblock
report (2026-11-28, section 4.4) specifies on top of the issuance core
(test_sinax_licensing.py):

  * On a CONFIRMED payment event for the P14 link SKU, issue exactly
    one delivery package per payment id: the signed license payload
    (licensing.issue_license), the versioned library snapshot tag
    recorded at issuance, and certificate data naming the licensee,
    seats, term dates, and snapshot tag.
  * The delivery is written to the licensing delivery ledger
    (licensee, seats, term, tag, payment reference) — durably, so
    idempotency holds across processes (the W-219 pattern).
  * Unpaid / pending / failed / refunded events issue NOTHING.
  * A confirmed event missing its snapshot tag is an operator error
    and raises — a paid delivery must never silently skip.
"""

import pytest

from sincor2.sinax.delivery import (
    DeliveryError,
    DeliveryLedger,
    deliver_on_payment,
)
from sincor2.sinax.licensing import TERM_DAYS, verify_license

SECRET = "test-issuer-secret"
T0 = 1_700_000_000
TAG = "sinax-v2026.11.23"


def _event(payment_id="pay_001", status="paid", licensee="Acme Proofs Inc",
           seats=2):
    return {
        "payment_id": payment_id,
        "status": status,
        "licensee": licensee,
        "seats": seats,
    }


@pytest.fixture()
def ledger_path(tmp_path):
    return tmp_path / "delivery_ledger.json"


def _deliver(ledger_path, event, tag=TAG):
    return deliver_on_payment(
        event, SECRET, snapshot_tag=tag,
        ledger=DeliveryLedger(ledger_path), delivered_at=T0)


def test_confirmed_payment_issues_one_package(ledger_path):
    pkg = _deliver(ledger_path, _event())
    assert pkg is not None
    assert pkg.payment_id == "pay_001"
    assert pkg.snapshot_tag == TAG
    cert = pkg.certificate
    assert cert["licensee"] == "Acme Proofs Inc"
    assert cert["seats"] == 2
    assert cert["issued_at"] == T0
    assert cert["expires_at"] == T0 + TERM_DAYS * 86_400
    assert cert["snapshot_tag"] == TAG
    assert cert["license_id"] == pkg.license_payload["license_id"]
    # The delivered license verifies offline, like a buyer would check.
    lic = verify_license(pkg.license_payload, SECRET, at=T0 + 60)
    assert lic.licensee == "Acme Proofs Inc"
    # Exactly one ledger record, keyed by the payment reference.
    records = DeliveryLedger(ledger_path).records()
    assert len(records) == 1
    rec = records["pay_001"]
    assert rec["license_id"] == pkg.license_payload["license_id"]
    assert rec["snapshot_tag"] == TAG
    assert rec["licensee"] == "Acme Proofs Inc"
    assert rec["seats"] == 2


def test_delivery_is_idempotent_per_payment_id(ledger_path):
    first = _deliver(ledger_path, _event())
    second = _deliver(ledger_path, _event())
    assert second.license_payload["license_id"] == \
        first.license_payload["license_id"]
    assert second.certificate == first.certificate
    assert len(DeliveryLedger(ledger_path).records()) == 1


def test_idempotency_survives_a_fresh_ledger_instance(ledger_path):
    first = _deliver(ledger_path, _event())
    # A new process/operator session on the same store sees the record.
    again = deliver_on_payment(
        _event(), SECRET, snapshot_tag=TAG,
        ledger=DeliveryLedger(ledger_path), delivered_at=T0 + 999)
    assert again.license_payload["license_id"] == \
        first.license_payload["license_id"]
    assert again.delivered_at == first.delivered_at  # original, not re-issued
    assert len(DeliveryLedger(ledger_path).records()) == 1


@pytest.mark.parametrize("status", ["pending", "unpaid", "failed",
                                    "refunded", "chargeback", "created"])
def test_unconfirmed_events_issue_nothing(ledger_path, status):
    assert _deliver(ledger_path, _event(status=status)) is None
    assert DeliveryLedger(ledger_path).records() == {}


def test_distinct_payments_issue_distinct_packages(ledger_path):
    a = _deliver(ledger_path, _event(payment_id="pay_a"))
    b = _deliver(ledger_path, _event(payment_id="pay_b",
                                     licensee="Beta Labs LLC", seats=1))
    assert a.license_payload["license_id"] != b.license_payload["license_id"]
    assert len(DeliveryLedger(ledger_path).records()) == 2


def test_confirmed_payment_without_snapshot_tag_raises(ledger_path):
    with pytest.raises(DeliveryError):
        deliver_on_payment(
            _event(), SECRET, snapshot_tag="",
            ledger=DeliveryLedger(ledger_path), delivered_at=T0)
    assert DeliveryLedger(ledger_path).records() == {}


def test_confirmed_payment_without_payment_id_raises(ledger_path):
    with pytest.raises(DeliveryError):
        _deliver(ledger_path, _event(payment_id=""))
    assert DeliveryLedger(ledger_path).records() == {}

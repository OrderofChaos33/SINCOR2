"""Base44 fixes #2 and #3 — PayPal webhook + refund revocation.

Fix #2: the JSON webhook dispatch in paypal_webhook() switched on
event_type with NO signature verification — a forged
PAYMENT.SALE.COMPLETED post could mint orders. It is deleted; JSON posts
are rejected and only the PayPal-verified IPN path (cmd=_notify-validate)
handles events.

Fix #3: refunds revoke entitlements. _handle_paypal_refund (and the
verified IPN refund branch, previously a bare logger.info) now flips the
order's delivery_status to 'revoked' in the orders store and runs the
payment_finality revoker registry; billing registers a real revoker for
orders so the finality dispute path revokes billing access too.
"""

import shutil
import sqlite3
import urllib.request

import pytest

import sincor2.mvp_app as mvp
import sincor2.mvp_blueprints.billing as billing
import sincor2.payment_finality as pf
from sincor2.payment_ledger import PaymentRecord, PaymentState

SALE_ID = "SALE-TEST-123"


@pytest.fixture()
def orders_db(tmp_path, monkeypatch):
    """Point the app + billing module at a throwaway copy of the orders DB."""
    dst = tmp_path / "orders.db"
    shutil.copy(mvp.DB_PATH, dst)
    monkeypatch.setattr(mvp, "DB_PATH", str(dst))
    monkeypatch.setattr(billing, "DB_PATH", str(dst))
    monkeypatch.setenv("LEGACY_FIAT_PAYMENTS_ENABLED", "true")
    return str(dst)


def _seed_order(db_path, *, delivery_status="delivered"):
    conn = sqlite3.connect(db_path)
    conn.execute(
        """INSERT OR REPLACE INTO orders
           (order_id, paypal_order_id, customer_email, product_name, amount,
            currency, payment_status, delivery_status, delivery_url,
            order_type, created_at, updated_at, metadata)
           VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
        ("ORD-TEST-1", SALE_ID, "buyer@example.com", "PayPal Purchase", 49.0,
         "USD", "completed", delivery_status, "/my-orders?email=buyer@example.com",
         "paypal", "2026-11-29T00:00:00", "2026-11-29T00:00:00", "{}"),
    )
    conn.commit()
    conn.close()


def _order(db_path):
    conn = sqlite3.connect(db_path)
    conn.row_factory = sqlite3.Row
    row = conn.execute(
        "SELECT * FROM orders WHERE paypal_order_id=?", (SALE_ID,)).fetchone()
    conn.close()
    return dict(row) if row else None


class _FakeResp:
    def __init__(self, body=b"VERIFIED"):
        self._body = body

    def read(self):
        return self._body

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False


@pytest.fixture()
def verified_ipn(monkeypatch):
    monkeypatch.setattr(
        urllib.request, "urlopen", lambda req, timeout=10: _FakeResp())


class TestJsonWebhookDeleted:
    def test_json_payment_completed_cannot_mint_order(self, orders_db):
        client = mvp.app.test_client()
        resp = client.post("/api/paypal/webhook", json={
            "event_type": "PAYMENT.SALE.COMPLETED",
            "resource": {
                "id": SALE_ID,
                "amount": {"total": "49.00", "currency": "USD"},
                "payer": {"payer_info": {"email": "attacker@example.com"}},
            },
        })
        assert resp.status_code == 400
        assert _order(orders_db) is None  # no order minted from a forged post

    def test_json_refund_cannot_touch_order(self, orders_db):
        _seed_order(orders_db)
        client = mvp.app.test_client()
        resp = client.post("/api/paypal/webhook", json={
            "event_type": "PAYMENT.SALE.REFUNDED",
            "resource": {"sale_id": SALE_ID, "amount": {"total": "49.00"}},
        })
        assert resp.status_code == 400
        order = _order(orders_db)
        assert order["payment_status"] == "completed"
        assert order["delivery_status"] == "delivered"


class TestIpnPathIntact:
    def test_verified_ipn_completed_creates_order(self, orders_db, verified_ipn):
        client = mvp.app.test_client()
        resp = client.post("/api/paypal/webhook", data={
            "payment_status": "Completed",
            "txn_id": "TXN-IPN-1",
            "payer_email": "buyer@example.com",
            "mc_gross": "49.00",
            "mc_currency": "USD",
            # W-250: a genuine IPN carries the merchant receiver.
            "receiver_email": "court@getsincor.com",
        })
        assert resp.status_code == 200
        conn = sqlite3.connect(orders_db)
        row = conn.execute(
            "SELECT payment_status FROM orders WHERE paypal_order_id='TXN-IPN-1'"
        ).fetchone()
        conn.close()
        assert row is not None and row[0] == "completed"

    def test_unverified_ipn_rejected(self, orders_db, monkeypatch):
        monkeypatch.setattr(
            urllib.request, "urlopen",
            lambda req, timeout=10: _FakeResp(b"INVALID"))
        client = mvp.app.test_client()
        resp = client.post("/api/paypal/webhook", data={
            "payment_status": "Completed",
            "txn_id": "TXN-FORGED",
            "payer_email": "attacker@example.com",
            "mc_gross": "49.00",
        })
        assert resp.status_code == 200
        assert resp.get_data(as_text=True) == "INVALID"
        conn = sqlite3.connect(orders_db)
        row = conn.execute(
            "SELECT 1 FROM orders WHERE paypal_order_id='TXN-FORGED'").fetchone()
        conn.close()
        assert row is None


class TestRefundRevokesEntitlement:
    def test_verified_ipn_refund_revokes_delivery(self, orders_db, verified_ipn):
        _seed_order(orders_db)
        client = mvp.app.test_client()
        resp = client.post("/api/paypal/webhook", data={
            "payment_status": "Refunded",
            "txn_id": SALE_ID,
            "payer_email": "buyer@example.com",
            "mc_gross": "49.00",
            # W-250: a genuine IPN carries the merchant receiver.
            "receiver_email": "court@getsincor.com",
        })
        assert resp.status_code == 200
        order = _order(orders_db)
        assert order["payment_status"] == "refunded"
        # The entitlement itself is gone — not just the payment flag.
        assert order["delivery_status"] == "revoked"

    def test_handle_paypal_refund_revokes_delivery(self, orders_db):
        _seed_order(orders_db)
        with mvp.app.app_context():
            summary = billing._revoke_refunded_entitlements(
                SALE_ID, {"amount": {"total": "49.00"}})
        assert summary["revoked_orders"] == 1
        assert _order(orders_db)["delivery_status"] == "revoked"

    def test_revocation_is_idempotent(self, orders_db):
        _seed_order(orders_db)
        with mvp.app.app_context():
            first = billing._set_orders_delivery_revoked(paypal_order_id=SALE_ID)
            second = billing._set_orders_delivery_revoked(paypal_order_id=SALE_ID)
        assert first == 1 and second == 0

    def test_registered_revoker_revokes_billing_order(self, orders_db):
        """The payment_finality registry now has a real orders revoker."""
        billing._register_orders_entitlement_revoker()
        assert billing._orders_entitlement_revoker in pf._revokers
        _seed_order(orders_db)
        record = PaymentRecord(
            payment_id="paypal:" + SALE_ID,
            owner="buyer@example.com",
            amount_atomic=4900,
            amount_display=49.0,
            currency="USD",
            provider="legacy",
            provider_evidence={"paypal_order_id": SALE_ID},
            entitlements={"paypal_order_id": SALE_ID, "order_id": "ORD-TEST-1"},
            state=PaymentState.DISPUTED,
        )
        with mvp.app.app_context():
            results = pf._revoke_entitlements(record)
        assert any(r.get("ok") and r["result"].get("revoked_orders") == 1
                   for r in results)
        assert _order(orders_db)["delivery_status"] == "revoked"

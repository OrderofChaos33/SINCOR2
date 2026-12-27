"""Post-sale chain for current offers (2026-12-11).

Before this chain, a verified PayPal IPN for a current offer wrote
one anonymous orders row ('PayPal IPN Purchase'), sent nothing, and
anchored nothing. These tests pin the new behavior end to end:

  * the product is identified from the IPN (plan id / link code /
    item name / amount) and the order carries its real name;
  * fulfillment sends the buyer ONE plain-words email as Court, and
    digital products are delivered in that email by an auto-minted
    download token;
  * the payment lands in payments-inbox.jsonl with the delivered_at
    the CRM cadence anchors on;
  * duplicates never re-fulfill, re-email, or re-append;
  * unknown products are recorded honestly and never guessed into a
    fulfillment;
  * ANTIVENOM renewals record the payment without a second welcome;
  * refunds still revoke delivery (Base44 fix #3, on the new rows).
"""

import json
import shutil
import sqlite3
import subprocess
import urllib.request

import pytest

import sincor2.mvp_app as mvp
import sincor2.mvp_blueprints.billing as billing
import sincor2.postsale as postsale
from sincor2 import storefront
from sincor2.email_sender import EmailSender
from sincor2.governance.money_gate import reset_money_boundary


@pytest.fixture(autouse=True)
def _fresh_boundary():
    reset_money_boundary()
    yield
    reset_money_boundary()


class _FakeResp:
    def __init__(self, body=b"VERIFIED"):
        self._body = body

    def read(self):
        return self._body

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False


# The catalog's real digital-download products were eliminated by
# founder order on 2026-12-27. The postsale digital branch is generic
# machinery; the chain tests exercise it against this synthetic offer,
# which the chain fixture registers for the duration of each test.
TEST_DIGITAL_OFFER = {
    "key": "test-digital-guide",
    "product_name": "Test Digital Guide",
    "tier": "Test Digital Guide",
    "product_line": "STORE",
    "kind": "digital",
    "price_usd": 49.0,
    "store_slug": "test-digital-guide",
    "ncp_codes": set(),
    "plan_ids": set(),
    "item_names": {"test digital guide"},
    "detail": (
        "The guide holds the worked example the digital delivery "
        "chain is tested against, end to end."),
    "next_step": "Download your copy now, while the link is fresh.",
}


@pytest.fixture()
def verified_ipn(monkeypatch):
    monkeypatch.setattr(
        urllib.request, "urlopen", lambda req, timeout=10: _FakeResp())


class FakeSender:
    """Records purchase emails instead of sending them."""

    def __init__(self, status="sent"):
        self.status = status
        self.purchase_emails = []

    def send_purchase_email(self, **kwargs):
        self.purchase_emails.append(kwargs)
        return {"status": self.status, "message_id": "fake-1"}

    def send_thank_you_email(self, **kwargs):  # legacy path sentinel
        raise AssertionError(
            "current offers must never get the legacy thank-you email")


@pytest.fixture()
def chain(tmp_path, monkeypatch):
    """App + billing pointed at a throwaway orders DB and inbox."""
    dst = tmp_path / "orders.db"
    shutil.copy(mvp.DB_PATH, dst)
    monkeypatch.setattr(mvp, "DB_PATH", str(dst))
    monkeypatch.setattr(billing, "DB_PATH", str(dst))
    monkeypatch.setenv("LEGACY_FIAT_PAYMENTS_ENABLED", "true")
    inbox = tmp_path / "payments-inbox.jsonl"
    monkeypatch.setenv("SINCOR_PAYMENTS_INBOX_PATH", str(inbox))
    sender = FakeSender()
    monkeypatch.setattr(billing, "email_sender", sender)
    monkeypatch.setattr(
        postsale, "OFFERS", postsale.OFFERS + [TEST_DIGITAL_OFFER])
    monkeypatch.setattr(
        postsale, "OFFERS_BY_KEY",
        {**postsale.OFFERS_BY_KEY,
         TEST_DIGITAL_OFFER["key"]: TEST_DIGITAL_OFFER})
    by_slug = dict(storefront._PRODUCTS_BY_SLUG)
    by_slug[TEST_DIGITAL_OFFER["store_slug"]] = {
        "slug": TEST_DIGITAL_OFFER["store_slug"], "listed": False,
        "name": TEST_DIGITAL_OFFER["product_name"],
        "deliverable": "Test-Digital-Guide.pdf"}
    monkeypatch.setattr(storefront, "_PRODUCTS_BY_SLUG", by_slug)
    # billing binds mvp_app's namespace, so this one dict is the
    # PRODUCT_CATALOG both modules route fulfillment through.
    monkeypatch.setitem(
        mvp.PRODUCT_CATALOG, TEST_DIGITAL_OFFER["product_name"],
        {"type": "postsale_digital",
         "postsale_key": TEST_DIGITAL_OFFER["key"]})
    return {"db": str(dst), "inbox": str(inbox), "sender": sender,
            "client": mvp.app.test_client()}


def _post_ipn(client, **fields):
    # A genuine verified IPN always carries the merchant receiver;
    # W-250 binds on it. Default to SINCOR's so these posts model a
    # real PayPal message unless a test overrides the receiver.
    fields.setdefault("receiver_email", "court@getsincor.com")
    fields.setdefault("receiver_id", "SINCORMERCH")
    return client.post("/api/paypal/webhook", data=fields)


def _orders(db_path, txn_id):
    conn = sqlite3.connect(db_path)
    conn.row_factory = sqlite3.Row
    rows = conn.execute(
        "SELECT * FROM orders WHERE paypal_order_id=?",
        (txn_id,)).fetchall()
    conn.close()
    return [dict(r) for r in rows]


def _inbox(path):
    try:
        with open(path, encoding="utf-8") as fh:
            return [json.loads(line) for line in fh if line.strip()]
    except FileNotFoundError:
        return []


PILOT_IPN = {
    "payment_status": "Completed",
    "txn_id": "TXN-PILOT-1",
    "payer_email": "buyer@example.com",
    "first_name": "Jamie",
    "last_name": "Rivera",
    "item_name": "Start with the Pilot",
    "mc_gross": "3500.00",
    "mc_currency": "USD",
}


class TestResolver:
    def test_plan_id_identifies_antivenom_tier(self):
        offer, ev = postsale.resolve_paypal_product({
            "item_number": "P-9HC01350EL644452DNMAW36A",
            "txn_type": "subscr_payment", "mc_gross": "1497.00"})
        assert offer["key"] == "antivenom-warden"
        assert ev.startswith("plan_id:")

    def test_ncp_code_identifies_pilot(self):
        offer, _ = postsale.resolve_paypal_product({
            "item_number": "KDEQPUQKQH46W", "mc_gross": "3500.00"})
        assert offer["key"] == "venom-pilot"

    def test_item_name_identifies_flagship(self):
        offer, _ = postsale.resolve_paypal_product({
            "item_name": "Flagship BITE", "mc_gross": "9500.00"})
        assert offer["key"] == "venom-flagship"

    def test_unique_amount_identifies_shield(self):
        offer, _ = postsale.resolve_paypal_product({"mc_gross": "19500.00"})
        assert offer["key"] == "shield"

    def test_subscription_price_without_subscription_evidence(self):
        offer, _ = postsale.resolve_paypal_product({"mc_gross": "497.00"})
        assert offer is None

    def test_subscription_price_with_subscription_evidence(self):
        offer, _ = postsale.resolve_paypal_product({
            "mc_gross": "497.00", "txn_type": "subscr_payment",
            "subscr_id": "I-TEST123"})
        assert offer["key"] == "antivenom-sentinel"

    def test_unknown_stays_unknown(self):
        offer, _ = postsale.resolve_paypal_product({
            "item_name": "Mystery Widget", "mc_gross": "123.45"})
        assert offer is None


class TestPilotChain:
    def test_pilot_ipn_confirms_and_anchors(self, chain, verified_ipn):
        resp = _post_ipn(chain["client"], **PILOT_IPN)
        assert resp.status_code == 200

        orders = _orders(chain["db"], "TXN-PILOT-1")
        assert len(orders) == 1
        order = orders[0]
        assert order["product_name"] == "VENOM Pilot"
        # Loop H2: a human service is confirmed at payment, NOT
        # delivered — the written scope has not been confirmed yet.
        assert order["delivery_status"] == "processing"
        metadata = json.loads(order["metadata"])
        assert metadata["postsale_product"] == "venom-pilot"
        assert metadata["confirmed_at"]
        assert "delivered_at" not in metadata

        emails = chain["sender"].purchase_emails
        assert len(emails) == 1
        assert emails[0]["customer_email"] == "buyer@example.com"
        assert emails[0]["customer_name"] == "Jamie Rivera"
        assert "VENOM Pilot" in emails[0]["subject"]
        # Zero-call Pilot (2026-12-17): kickoff is arranged in writing
        # after payment; the confirmation email asks for the written
        # scope inputs, never a scope call.
        assert "scope call" not in emails[0]["text_content"]
        assert "written scope" in emails[0]["text_content"]

        lines = _inbox(chain["inbox"])
        assert len(lines) == 1
        line = lines[0]
        assert line["event_id"] == "TXN-PILOT-1"
        assert line["tier"] == "Pilot"
        assert line["amount"] == 3500.0
        assert line["amount_usd"] == 3500.0
        assert line["delivered_at"] is None

    def test_duplicate_ipn_never_double_delivers(self, chain,
                                                  verified_ipn):
        _post_ipn(chain["client"], **PILOT_IPN)
        _post_ipn(chain["client"], **PILOT_IPN)
        assert len(_orders(chain["db"], "TXN-PILOT-1")) == 1
        assert len(chain["sender"].purchase_emails) == 1
        assert len(_inbox(chain["inbox"])) == 1

    def test_burst_payments_with_shared_txn_prefix_both_recorded(
            self, chain, verified_ipn):
        # Regression: order_id once embedded only txn_id[:8] beside a
        # seconds-resolution timestamp, so two payments in the same
        # second whose txn ids shared an 8-char prefix collided on
        # the UNIQUE constraint and the second payment vanished.
        first = dict(PILOT_IPN, txn_id="SIM-TXN-AAAA1")
        second = dict(PILOT_IPN, txn_id="SIM-TXN-BBBB2",
                      payer_email="other@example.com")
        _post_ipn(chain["client"], **first)
        _post_ipn(chain["client"], **second)
        assert len(_orders(chain["db"], "SIM-TXN-AAAA1")) == 1
        assert len(_orders(chain["db"], "SIM-TXN-BBBB2")) == 1
        assert len(_inbox(chain["inbox"])) == 2

    def test_email_failure_keeps_payment_captured(self, chain,
                                                  verified_ipn,
                                                  monkeypatch):
        monkeypatch.setattr(chain["sender"], "status", "failed")
        resp = _post_ipn(chain["client"], **PILOT_IPN)
        assert resp.status_code == 200
        order = _orders(chain["db"], "TXN-PILOT-1")[0]
        assert order["delivery_status"] == "processing"
        lines = _inbox(chain["inbox"])
        assert len(lines) == 1
        assert lines[0]["delivered_at"] is None

    def test_refund_revokes_postsale_delivery(self, chain, verified_ipn):
        # Real refund shape (Loop H5): the refund IPN carries its OWN
        # new txn_id; the original payment is named in parent_txn_id.
        _post_ipn(
            chain["client"], payment_status="Completed",
            txn_id="TXN-DIGI-R", payer_email="buyer@example.com",
            first_name="Jamie", item_name="Test Digital Guide",
            mc_gross="49.00", mc_currency="USD")
        assert _orders(chain["db"], "TXN-DIGI-R")[0][
            "delivery_status"] == "delivered"
        resp = _post_ipn(
            chain["client"], payment_status="Refunded",
            txn_id="TXN-REFUND-NEW", parent_txn_id="TXN-DIGI-R",
            payer_email="buyer@example.com", mc_gross="-49.00")
        assert resp.status_code == 200
        order = _orders(chain["db"], "TXN-DIGI-R")[0]
        assert order["payment_status"] == "refunded"
        assert order["delivery_status"] == "revoked"


class TestDigitalChain:
    def test_digital_ipn_emails_working_download_token(
            self, chain, verified_ipn):
        resp = _post_ipn(
            chain["client"], payment_status="Completed",
            txn_id="TXN-DIGI-1", payer_email="buyer@example.com",
            first_name="Jamie", item_name="Test Digital Guide",
            mc_gross="49.00", mc_currency="USD")
        assert resp.status_code == 200

        emails = chain["sender"].purchase_emails
        assert len(emails) == 1
        body = emails[0]["text_content"]
        assert "/store/download/test-digital-guide?token=" in body
        token = body.split("token=")[1].split()[0].strip()
        secret = mvp.app.config.get("SECRET_KEY", "")
        assert storefront.verify_download_token(
            token, "test-digital-guide", secret=secret)

        order = _orders(chain["db"], "TXN-DIGI-1")[0]
        assert order["product_name"] == "Test Digital Guide"
        assert order["delivery_status"] == "delivered"
        assert "token=" in order["delivery_url"]


class TestUnknownProduct:
    def test_unknown_recorded_never_fulfilled(self, chain, verified_ipn):
        resp = _post_ipn(
            chain["client"], payment_status="Completed",
            txn_id="TXN-UNK-1", payer_email="buyer@example.com",
            item_name="Mystery Widget", mc_gross="123.45",
            mc_currency="USD")
        assert resp.status_code == 200
        order = _orders(chain["db"], "TXN-UNK-1")[0]
        assert order["product_name"] == "Mystery Widget"
        assert json.loads(order["metadata"])["unidentified"] is True
        assert chain["sender"].purchase_emails == []
        lines = _inbox(chain["inbox"])
        assert len(lines) == 1
        assert lines[0]["tier"] == "unknown"
        assert lines[0]["delivered_at"] is None


class TestPriceAndCurrencyChecks:
    """Loop H1/L2: identification is not proof of payment."""

    def test_underpayment_never_fulfills(self, chain, verified_ipn):
        resp = _post_ipn(chain["client"], **dict(
            PILOT_IPN, txn_id="TXN-CHEAP-1", mc_gross="0.01"))
        assert resp.status_code == 200
        order = _orders(chain["db"], "TXN-CHEAP-1")[0]
        metadata = json.loads(order["metadata"])
        assert metadata["unidentified"] is True
        assert "3500" in metadata["price_mismatch"]
        assert chain["sender"].purchase_emails == []
        lines = _inbox(chain["inbox"])
        assert lines[0]["tier"] == "unknown"

    def test_wrong_currency_never_fulfills(self, chain, verified_ipn):
        _post_ipn(chain["client"], **dict(
            PILOT_IPN, txn_id="TXN-EUR-1", mc_currency="EUR"))
        order = _orders(chain["db"], "TXN-EUR-1")[0]
        assert json.loads(order["metadata"])["unidentified"] is True
        assert chain["sender"].purchase_emails == []

    def test_digital_underpayment_mints_no_token(
            self, chain, verified_ipn):
        _post_ipn(
            chain["client"], payment_status="Completed",
            txn_id="TXN-CHEAP-D", payer_email="buyer@example.com",
            item_name="Test Digital Guide", mc_gross="0.01",
            mc_currency="USD")
        assert chain["sender"].purchase_emails == []
        order = _orders(chain["db"], "TXN-CHEAP-D")[0]
        assert "token=" not in (order["delivery_url"] or "")


def _insert_order(db_path, **over):
    import sqlite3 as _sq
    row = {
        "order_id": "IPN-CRASH-1", "paypal_order_id": "TXN-CRASH-1",
        "customer_email": "buyer@example.com",
        "product_name": "Test Digital Guide", "amount": 49.0,
        "currency": "USD", "payment_status": "completed",
        "delivery_status": "processing",
        "delivery_url": "/my-orders?email=buyer@example.com",
        "order_type": "postsale_digital",
        "created_at": "2026-12-11T00:00:00",
        "updated_at": "2026-12-11T00:00:00",
        "metadata": json.dumps({
            "txn_id": "TXN-CRASH-1", "source": "paypal_ipn",
            "postsale_product": "test-digital-guide",
            "identified_by": "item_name:test digital guide"}),
    }
    row.update(over)
    conn = _sq.connect(db_path)
    conn.execute(
        "INSERT INTO orders (order_id, paypal_order_id, customer_email,"
        " product_name, amount, currency, payment_status,"
        " delivery_status, delivery_url, order_type, created_at,"
        " updated_at, metadata) VALUES (:order_id, :paypal_order_id,"
        " :customer_email, :product_name, :amount, :currency,"
        " :payment_status, :delivery_status, :delivery_url,"
        " :order_type, :created_at, :updated_at, :metadata)", row)
    conn.commit()
    conn.close()


class TestResumeOnRedelivery:
    """Loop H3: a crash between insert and fulfillment must not
    strand the buyer; the redelivery finishes the order."""

    def test_unfinished_order_resumes(self, chain, verified_ipn):
        # Simulate the crash window: a committed postsale order that
        # never got fulfillment or its inbox line.
        import sqlite3 as _sq
        conn = _sq.connect(chain["db"])
        conn.execute(
            "INSERT INTO orders (order_id, paypal_order_id, "
            "customer_email, product_name, amount, currency, "
            "payment_status, delivery_status, delivery_url, "
            "order_type, created_at, updated_at, metadata) VALUES "
            "(?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            ("IPN-CRASH-1", "TXN-CRASH-1", "buyer@example.com",
             "Test Digital Guide", 49.0, "USD", "completed",
             "processing", "/my-orders?email=buyer@example.com",
             "postsale_digital", "2026-12-11T00:00:00",
             "2026-12-11T00:00:00",
             json.dumps({"txn_id": "TXN-CRASH-1",
                         "source": "paypal_ipn",
                         "postsale_product": "test-digital-guide",
                         "identified_by": "item_name:test digital guide"})))
        conn.commit()
        conn.close()

        _post_ipn(
            chain["client"], payment_status="Completed",
            txn_id="TXN-CRASH-1", payer_email="buyer@example.com",
            first_name="Jamie", item_name="Test Digital Guide",
            mc_gross="49.00", mc_currency="USD")
        order = _orders(chain["db"], "TXN-CRASH-1")[0]
        assert order["delivery_status"] == "delivered"
        assert len(chain["sender"].purchase_emails) == 1
        assert len(_inbox(chain["inbox"])) == 1

        # A third delivery changes nothing further.
        _post_ipn(
            chain["client"], payment_status="Completed",
            txn_id="TXN-CRASH-1", payer_email="buyer@example.com",
            first_name="Jamie", item_name="Test Digital Guide",
            mc_gross="49.00", mc_currency="USD")
        assert len(chain["sender"].purchase_emails) == 1
        assert len(_inbox(chain["inbox"])) == 1

    def test_resume_rechecks_price(self, chain, verified_ipn):
        # Round-2 N3: a stored row whose amount contradicts the
        # catalog is not fulfilled on trust, even on redelivery.
        _insert_order(chain["db"], amount=0.01)
        _post_ipn(
            chain["client"], payment_status="Completed",
            txn_id="TXN-CRASH-1", payer_email="buyer@example.com",
            item_name="Test Digital Guide", mc_gross="0.01",
            mc_currency="USD")
        assert chain["sender"].purchase_emails == []
        order = _orders(chain["db"], "TXN-CRASH-1")[0]
        assert order["delivery_status"] == "processing"
        assert json.loads(order["metadata"])["resume_blocked"]

    def test_resume_skips_refunded_order(self, chain, verified_ipn):
        _insert_order(chain["db"], payment_status="refunded")
        _post_ipn(
            chain["client"], payment_status="Completed",
            txn_id="TXN-CRASH-1", payer_email="buyer@example.com",
            item_name="Test Digital Guide", mc_gross="49.00",
            mc_currency="USD")
        assert chain["sender"].purchase_emails == []
        assert _inbox(chain["inbox"]) == []


class TestStubModeIsNotDelivery:
    def test_stub_email_leaves_order_processing(
            self, chain, verified_ipn, monkeypatch):
        monkeypatch.setattr(chain["sender"], "status", "stub")
        _post_ipn(
            chain["client"], payment_status="Completed",
            txn_id="TXN-STUB-1", payer_email="buyer@example.com",
            item_name="Test Digital Guide", mc_gross="49.00",
            mc_currency="USD")
        order = _orders(chain["db"], "TXN-STUB-1")[0]
        assert order["delivery_status"] == "processing"
        assert _inbox(chain["inbox"])[0]["delivered_at"] is None


class TestAntivenomRenewals:
    FIRST = {
        "payment_status": "Completed", "txn_type": "subscr_payment",
        "txn_id": "TXN-AV-1", "subscr_id": "I-AVTEST",
        "payer_email": "buyer@example.com", "first_name": "Jamie",
        "item_number": "P-03U19506VV3585142NMAW3HA",
        "mc_gross": "497.00", "mc_currency": "USD",
    }

    def test_first_payment_welcomes_renewal_does_not(
            self, chain, verified_ipn):
        _post_ipn(chain["client"], **self.FIRST)
        assert len(chain["sender"].purchase_emails) == 1
        first = _orders(chain["db"], "TXN-AV-1")[0]
        assert first["product_name"] == "ANTIVENOM Sentinel"
        assert first["delivery_status"] == "delivered"

        second = dict(self.FIRST, txn_id="TXN-AV-2")
        _post_ipn(chain["client"], **second)
        assert len(chain["sender"].purchase_emails) == 1  # no re-welcome
        renewal = _orders(chain["db"], "TXN-AV-2")[0]
        assert json.loads(renewal["metadata"])["renewal"] is True
        lines = _inbox(chain["inbox"])
        assert len(lines) == 2
        assert lines[1]["delivered_at"] is None

    def test_second_distinct_subscription_gets_its_welcome(
            self, chain, verified_ipn):
        # Loop M1: renewal is per-subscription (subscr_id), not
        # per-buyer. A second estate/seat is a new purchase.
        _post_ipn(chain["client"], **self.FIRST)
        other = dict(self.FIRST, txn_id="TXN-AV-OTHER",
                     subscr_id="I-AVOTHER")
        _post_ipn(chain["client"], **other)
        assert len(chain["sender"].purchase_emails) == 2
        order = _orders(chain["db"], "TXN-AV-OTHER")[0]
        assert not json.loads(order["metadata"]).get("renewal")

    def test_first_payment_redelivery_after_sibling_welcome(
            self, chain, verified_ipn, monkeypatch):
        # Round-2 N5: payment #1's welcome fails (order processing);
        # payment #2 of the SAME subscription is treated as the
        # first and welcomed. When payment #1 is then redelivered,
        # resume must not email a second welcome.
        monkeypatch.setattr(chain["sender"], "status", "failed")
        _post_ipn(chain["client"], **self.FIRST)
        first = _orders(chain["db"], "TXN-AV-1")[0]
        assert first["delivery_status"] == "processing"
        chain["sender"].purchase_emails.clear()  # discard the attempt
        monkeypatch.setattr(chain["sender"], "status", "sent")
        second = dict(self.FIRST, txn_id="TXN-AV-2")
        _post_ipn(chain["client"], **second)
        assert len(chain["sender"].purchase_emails) == 1
        _post_ipn(chain["client"], **self.FIRST)  # redelivery of #1
        assert len(chain["sender"].purchase_emails) == 1
        first = _orders(chain["db"], "TXN-AV-1")[0]
        assert first["delivery_status"] == "delivered"
        assert json.loads(first["metadata"])["renewal"] is True

    def test_cancellation_marks_order_and_feeds_sender(
            self, chain, verified_ipn):
        # Loop M6: subscr_cancel matches the order via the subscr_id
        # in its metadata, and a cancellation line lands where the
        # care sender reads it.
        import os
        _post_ipn(chain["client"], **self.FIRST)
        resp = _post_ipn(
            chain["client"], txn_type="subscr_cancel",
            subscr_id="I-AVTEST", payer_email="buyer@example.com")
        assert resp.status_code == 200
        order = _orders(chain["db"], "TXN-AV-1")[0]
        assert order["delivery_status"] == "cancelled"
        cancel_path = os.path.join(
            os.path.dirname(chain["inbox"]),
            "subscription-cancellations.jsonl")
        with open(cancel_path, encoding="utf-8") as fh:
            lines = [json.loads(x) for x in fh if x.strip()]
        assert lines[0]["payer_email"] == "buyer@example.com"
        assert lines[0]["tier"] == "ANTIVENOM Sentinel"

    def test_cancellation_redelivery_writes_one_line(
            self, chain, verified_ipn):
        # Round-3 N8: PayPal redelivers cancel IPNs; the
        # cancellations file keeps exactly one line per event.
        import os
        _post_ipn(chain["client"], **self.FIRST)
        for _ in range(2):
            _post_ipn(
                chain["client"], txn_type="subscr_cancel",
                subscr_id="I-AVTEST", payer_email="buyer@example.com")
        cancel_path = os.path.join(
            os.path.dirname(chain["inbox"]),
            "subscription-cancellations.jsonl")
        with open(cancel_path, encoding="utf-8") as fh:
            lines = [x for x in fh if x.strip()]
        assert len(lines) == 1

    def test_cancellation_matches_despite_email_case(
            self, chain, verified_ipn):
        # Round-2 N4: matching is on subscr_id, not the raw
        # payer_email — a case-mismatched cancel IPN still lands.
        _post_ipn(chain["client"], **self.FIRST)
        _post_ipn(
            chain["client"], txn_type="subscr_cancel",
            subscr_id="I-AVTEST", payer_email="Buyer@Example.com")
        order = _orders(chain["db"], "TXN-AV-1")[0]
        assert order["delivery_status"] == "cancelled"
        assert order["payment_status"] == "cancelled"


class TestCatalogCoverage:
    def test_every_offer_routes_to_a_postsale_branch(self):
        for offer in postsale.OFFERS:
            info = mvp.PRODUCT_CATALOG[offer["product_name"]]
            assert info["postsale_key"] == offer["key"]
            expected = "postsale_" + (
                "digital" if offer["kind"] == "digital"
                else offer["kind"])
            assert info["type"] == expected


class TestSenderIdentity:
    def test_purchase_email_sends_as_court(self, monkeypatch):
        sender = EmailSender()
        captured = {}

        def fake_send_email(self, **kwargs):
            captured.update(kwargs)
            return {"status": "sent", "message_id": "x"}

        monkeypatch.setattr(EmailSender, "send_email", fake_send_email)
        sender.send_purchase_email(
            customer_email="buyer@example.com", customer_name="Jamie",
            subject="Your VENOM Pilot is booked in",
            text_content="Hi Jamie,\n\nThank you.",
            order_id="ORD-1", product_key="venom-pilot")
        assert captured["from_email"] == "court@getsincor.com"
        assert captured["from_name"] == "Court Jansma"


class TestCopyGate:
    """Every buyer-facing variant passes the humanizer gate."""

    def test_all_purchase_emails_pass_gate(self):
        gate = "/home/hatch/workspace/humanizer/humanizer_gate.py"
        for offer in postsale.OFFERS:
            subject, body = postsale.build_purchase_email(
                offer, "Alex", "ORD-TEST-1",
                "https://getsincor.com/store/download/x?token=abc")
            proc = subprocess.run(
                ["python3", gate, "-", "--check"],
                input=subject + "\n\n" + body,
                capture_output=True, text=True)
            assert proc.returncode == 0, (
                f"{offer['key']} failed the gate:\n{proc.stderr}")

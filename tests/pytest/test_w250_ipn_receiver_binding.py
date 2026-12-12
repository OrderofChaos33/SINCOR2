"""W-250 regression: PayPal IPN receiver binding (2026-12-12).

Red-team hunt 97 CONFIRMED: the IPN handler verified with PayPal
(cmd=_notify-validate) but never checked WHO the payment was made
to. VERIFIED only proves PayPal generated the message. An attacker
creates a button on their OWN PayPal account at the exact catalog
price, pays themselves (money returns to them minus the fee),
harvests the genuine IPN — receiver_email = the attacker's own
address — and replays it to SINCOR's webhook: a catalog order was
created and fulfilled while SINCOR received $0.

The fix binds every verified IPN to SINCOR's merchant account
before any order, fulfillment, subscription, or refund handling:

  * receiver_email must match the configured merchant email
    (env PAYPAL_MERCHANT_EMAIL, comma-separated allowed; default
    the store's configured email, court@getsincor.com);
  * a configured PAYPAL_MERCHANT_ID also binds receiver_id;
  * a missing receiver is a mismatch (a genuine IPN always
    carries one);
  * sandbox mode without an explicitly configured merchant email
    warns and allows (sandbox moves no real money, and the sandbox
    account's receiver is the sandbox address); live mode always
    enforces.

These tests reproduce the hunt-97 PoC (check A) plus the controls
around it. On the unfixed code the attack tests fail: the forged
IPN creates and fulfills an order.
"""

import json
import shutil
import sqlite3
import urllib.request

import pytest

import sincor2.mvp_app as mvp
import sincor2.mvp_blueprints.billing as billing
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


@pytest.fixture()
def verified_ipn(monkeypatch):
    monkeypatch.setattr(
        urllib.request, "urlopen", lambda req, timeout=10: _FakeResp())


class FakeSender:
    def __init__(self):
        self.purchase_emails = []

    def send_purchase_email(self, **kwargs):
        self.purchase_emails.append(kwargs)
        return {"status": "sent", "message_id": "fake-1"}

    def send_thank_you_email(self, **kwargs):
        raise AssertionError("legacy thank-you path must not run")


@pytest.fixture()
def chain(tmp_path, monkeypatch):
    dst = tmp_path / "orders.db"
    shutil.copy(mvp.DB_PATH, dst)
    monkeypatch.setattr(mvp, "DB_PATH", str(dst))
    monkeypatch.setattr(billing, "DB_PATH", str(dst))
    monkeypatch.setenv("LEGACY_FIAT_PAYMENTS_ENABLED", "true")
    monkeypatch.delenv("PAYPAL_MERCHANT_EMAIL", raising=False)
    monkeypatch.delenv("PAYPAL_MERCHANT_ID", raising=False)
    monkeypatch.delenv("PAYPAL_SANDBOX", raising=False)
    monkeypatch.delenv("PAYPAL_ENV", raising=False)
    inbox = tmp_path / "payments-inbox.jsonl"
    monkeypatch.setenv("SINCOR_PAYMENTS_INBOX_PATH", str(inbox))
    sender = FakeSender()
    monkeypatch.setattr(billing, "email_sender", sender)
    return {"db": str(dst), "inbox": str(inbox), "sender": sender,
            "client": mvp.app.test_client()}


def _orders(db_path, txn_id):
    conn = sqlite3.connect(db_path)
    conn.row_factory = sqlite3.Row
    rows = conn.execute(
        "SELECT * FROM orders WHERE paypal_order_id=?",
        (txn_id,)).fetchall()
    conn.close()
    return [dict(r) for r in rows]


def _inbox_lines(path):
    try:
        with open(path, encoding="utf-8") as fh:
            return [json.loads(line) for line in fh if line.strip()]
    except FileNotFoundError:
        return []


ATTACK_IPN = {
    "payment_status": "Completed",
    "txn_id": "TXN-ATK-W250",
    "payer_email": "attacker@evil.example",
    "first_name": "Att",
    "last_name": "Acker",
    "item_name": "Start with the Pilot",
    "mc_gross": "3500.00",
    "mc_currency": "USD",
    "receiver_email": "attacker@evil.example",
    "receiver_id": "ATTACKERMERCH",
}

LEGIT_IPN = dict(
    ATTACK_IPN,
    txn_id="TXN-LEGIT-W250",
    payer_email="buyer@example.com",
    first_name="Jamie",
    last_name="Rivera",
    receiver_email="court@getsincor.com",
    receiver_id="SINCORMERCH",
)


class TestReceiverBinding:
    def test_forged_receiver_exact_price_never_fulfills(
            self, chain, verified_ipn):
        """Hunt-97 PoC check A: genuine IPN, wrong receiver, exact
        catalog price and name. Must create nothing and send
        nothing."""
        resp = chain["client"].post("/api/paypal/webhook",
                                    data=ATTACK_IPN)
        assert resp.status_code == 200
        assert resp.get_data(as_text=True) == "REJECTED"
        assert _orders(chain["db"], "TXN-ATK-W250") == []
        assert chain["sender"].purchase_emails == []
        assert _inbox_lines(chain["inbox"]) == []

    def test_missing_receiver_never_fulfills(self, chain, verified_ipn):
        ipn = {k: v for k, v in LEGIT_IPN.items()
               if k not in ("receiver_email", "receiver_id")}
        resp = chain["client"].post("/api/paypal/webhook", data=ipn)
        assert resp.status_code == 200
        assert resp.get_data(as_text=True) == "REJECTED"
        assert _orders(chain["db"], "TXN-LEGIT-W250") == []
        assert chain["sender"].purchase_emails == []

    def test_legit_receiver_fulfills(self, chain, verified_ipn):
        """Control: the real merchant receiver keeps the whole
        post-sale chain working exactly as before."""
        resp = chain["client"].post("/api/paypal/webhook",
                                    data=LEGIT_IPN)
        assert resp.status_code == 200
        assert resp.get_data(as_text=True) == "OK"
        orders = _orders(chain["db"], "TXN-LEGIT-W250")
        assert len(orders) == 1
        assert orders[0]["product_name"] == "VENOM Pilot"
        assert len(chain["sender"].purchase_emails) == 1
        assert len(_inbox_lines(chain["inbox"])) == 1

    def test_receiver_match_is_case_insensitive(
            self, chain, verified_ipn):
        ipn = dict(LEGIT_IPN, receiver_email="Court@Getsincor.com")
        resp = chain["client"].post("/api/paypal/webhook", data=ipn)
        assert resp.get_data(as_text=True) == "OK"
        assert len(_orders(chain["db"], "TXN-LEGIT-W250")) == 1

    def test_env_configured_merchant_email_binds(
            self, chain, verified_ipn, monkeypatch):
        monkeypatch.setenv("PAYPAL_MERCHANT_EMAIL",
                           "merchant@example.com")
        good = dict(LEGIT_IPN, receiver_email="merchant@example.com")
        resp = chain["client"].post("/api/paypal/webhook", data=good)
        assert resp.get_data(as_text=True) == "OK"
        # The default store address no longer binds once an explicit
        # merchant email is configured.
        other = dict(LEGIT_IPN, txn_id="TXN-LEGIT-W250-B")
        resp = chain["client"].post("/api/paypal/webhook", data=other)
        assert resp.get_data(as_text=True) == "REJECTED"
        assert _orders(chain["db"], "TXN-LEGIT-W250-B") == []

    def test_merchant_id_binds_when_configured(
            self, chain, verified_ipn, monkeypatch):
        monkeypatch.setenv("PAYPAL_MERCHANT_ID", "SINCORMERCH")
        # receiver_id matches the configured merchant id even though
        # the account also carries another email alias.
        ipn = dict(LEGIT_IPN, receiver_email="alias@example.com")
        resp = chain["client"].post("/api/paypal/webhook", data=ipn)
        assert resp.get_data(as_text=True) == "OK"
        bad = dict(LEGIT_IPN, txn_id="TXN-LEGIT-W250-C",
                   receiver_email="alias@example.com",
                   receiver_id="SOMEONEELSE")
        resp = chain["client"].post("/api/paypal/webhook", data=bad)
        assert resp.get_data(as_text=True) == "REJECTED"
        assert _orders(chain["db"], "TXN-LEGIT-W250-C") == []

    def test_replay_of_legit_txn_still_deduped(
            self, chain, verified_ipn):
        client = chain["client"]
        client.post("/api/paypal/webhook", data=LEGIT_IPN)
        resp = client.post("/api/paypal/webhook", data=LEGIT_IPN)
        assert resp.get_data(as_text=True) == "OK"
        assert len(_orders(chain["db"], "TXN-LEGIT-W250")) == 1
        assert len(chain["sender"].purchase_emails) == 1
        assert len(_inbox_lines(chain["inbox"])) == 1

    def test_forged_receiver_refund_cannot_revoke(
            self, chain, verified_ipn):
        """The binding guards every dispatch, not just payments: a
        genuine refund IPN for the attacker's own transaction must
        not revoke a real buyer's delivered order."""
        client = chain["client"]
        client.post("/api/paypal/webhook", data=LEGIT_IPN)
        refund = {
            "payment_status": "Refunded",
            "txn_id": "TXN-ATK-REFUND",
            "parent_txn_id": "TXN-LEGIT-W250",
            "mc_gross": "-3500.00",
            "payer_email": "attacker@evil.example",
            "receiver_email": "attacker@evil.example",
        }
        resp = client.post("/api/paypal/webhook", data=refund)
        assert resp.get_data(as_text=True) == "REJECTED"
        orders = _orders(chain["db"], "TXN-LEGIT-W250")
        assert orders[0]["payment_status"] == "completed"

    def test_sandbox_without_configured_merchant_warns_and_allows(
            self, chain, verified_ipn, monkeypatch):
        """Court's sandbox tests must keep working tonight: sandbox
        IPNs carry the sandbox account's receiver, unknowable here.
        With no explicit merchant configured, sandbox mode allows
        (loudly logged); live mode never does."""
        monkeypatch.setenv("PAYPAL_SANDBOX", "true")
        resp = chain["client"].post("/api/paypal/webhook",
                                     data=ATTACK_IPN)
        assert resp.get_data(as_text=True) == "OK"

    def test_sandbox_with_configured_merchant_enforces(
            self, chain, verified_ipn, monkeypatch):
        monkeypatch.setenv("PAYPAL_SANDBOX", "true")
        monkeypatch.setenv("PAYPAL_MERCHANT_EMAIL",
                           "sb-merchant@example.com")
        resp = chain["client"].post("/api/paypal/webhook",
                                     data=ATTACK_IPN)
        assert resp.get_data(as_text=True) == "REJECTED"
        assert _orders(chain["db"], "TXN-ATK-W250") == []

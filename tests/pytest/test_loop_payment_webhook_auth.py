"""Loop scope: legacy POST /api/payment/webhook fulfilled orders from
unauthenticated, unsigned JSON.

Finding (seat-1 independent review, 2026-12-10, of main @ bad60f61b):
src/sincor2/app.py payment_webhook trusted request.get_json() verbatim
— order_id, customer_email, product_name, amount and payment_id all
attacker-supplied, no signature verification, no auth, no price lookup,
no idempotency — and passed it straight to
fulfillment_system.process_order, returning the minted order's
delivery_url to the anonymous caller. Probe: a forged "Enterprise"
order at $0.01 returned 200 with delivery_status "delivered"; an empty
{} post also minted a delivered order. The production billing
blueprint deleted this exact dispatch in Base44 fix #2; only verified
intake remains there (Stripe signature webhook, PayPal IPN verified
with PayPal).

Fixed contract (mirrors Base44 fix #2, fail closed):
  * EVERY post to the legacy route is rejected 400;
  * fulfillment_system.process_order is NEVER called, for any body,
    content type, or header set (there is no admin bypass leg);
  * no order data or delivery_url is ever returned;
  * malformed bodies get the same 400 — never a 500, and no exception
    text leaves the server;
  * the route stays registered (callers get a clear 400, not a 404).

Every test here fails on the pre-fix tree (200 + fulfillment called,
or 500 with leaked exception text) and passes on the fixed tree.
"""
from __future__ import annotations

import pytest

FORGED = {
    "id": "FORGED-001",
    "payer": {"email_address": "attacker@evil.example"},
    "purchase_units": [
        {"description": "Enterprise", "amount": {"value": "0.01"}}
    ],
}


class _FakeOrder:
    order_id = "FORGED-001"
    delivery_url = "/dashboard?email=attacker@evil.example&plan=Enterprise"

    class delivery_status:  # noqa: N801 - mimics the Enum member shape
        value = "delivered"


class _RecordingFulfillment:
    """Stands in for fulfillment_system; records every process_order call."""

    def __init__(self):
        self.calls = []

    async def process_order(self, order_data):
        self.calls.append(order_data)
        return _FakeOrder()


@pytest.fixture
def legacy_client(client, monkeypatch):
    # Use the shared conftest client: the legacy factory create_app()
    # must run before the module app's first request, so this suite
    # must not touch the module-level app directly (doing so breaks
    # every later create_app() caller in the process).
    from sincor2 import app as app_module

    recorder = _RecordingFulfillment()
    monkeypatch.setattr(app_module, "fulfillment_system", recorder)
    monkeypatch.setattr(app_module, "FULFILLMENT_AVAILABLE", True)
    return client, recorder


def _assert_rejected_clean(response, recorder):
    assert response.status_code == 400, response.get_data(as_text=True)
    assert recorder.calls == [], "fulfillment must never be called"
    body = response.get_data(as_text=True)
    assert "delivery_url" not in body
    assert "FORGED-001" not in body
    assert "delivered" not in body


def test_forged_payment_payload_rejected(legacy_client):
    client, recorder = legacy_client
    r = client.post("/api/payment/webhook", json=FORGED)
    _assert_rejected_clean(r, recorder)


def test_empty_json_object_rejected(legacy_client):
    client, recorder = legacy_client
    r = client.post("/api/payment/webhook", json={})
    _assert_rejected_clean(r, recorder)


def test_form_encoded_post_rejected(legacy_client):
    client, recorder = legacy_client
    r = client.post(
        "/api/payment/webhook",
        data={"payment_status": "Completed", "txn_id": "TXN-1"},
    )
    _assert_rejected_clean(r, recorder)


def test_no_body_rejected(legacy_client):
    client, recorder = legacy_client
    r = client.post("/api/payment/webhook")
    _assert_rejected_clean(r, recorder)


def test_malformed_json_is_400_not_500_and_leaks_nothing(legacy_client):
    client, recorder = legacy_client
    r = client.post(
        "/api/payment/webhook",
        data="not-json{{{",
        content_type="application/json",
    )
    _assert_rejected_clean(r, recorder)
    body = r.get_data(as_text=True)
    assert "Bad Request" not in body
    assert "could not convert" not in body


def test_bad_amount_shape_rejected(legacy_client):
    client, recorder = legacy_client
    payload = {
        "id": "FORGED-002",
        "purchase_units": [
            {"description": "Enterprise", "amount": {"value": "not-a-number"}}
        ],
    }
    r = client.post("/api/payment/webhook", json=payload)
    _assert_rejected_clean(r, recorder)
    assert "could not convert string to float" not in r.get_data(as_text=True)


def test_admin_headers_do_not_bypass(legacy_client, monkeypatch):
    monkeypatch.setenv("ADMIN_PASSWORD", "test-admin-secret")
    client, recorder = legacy_client
    r = client.post(
        "/api/payment/webhook",
        json=FORGED,
        headers={"X-Admin-Key": "test-admin-secret"},
    )
    _assert_rejected_clean(r, recorder)


def test_route_still_registered_for_post(app):
    rules = {
        (rule.rule, method)
        for rule in app.url_map.iter_rules()
        for method in rule.methods
    }
    assert ("/api/payment/webhook", "POST") in rules

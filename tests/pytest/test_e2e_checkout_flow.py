"""End-to-end checkout proof: gate -> PayPal (mocked HTTP) -> capture -> ledger.

This exercises the real PayPalClient against an httpx.MockTransport, so the
OAuth token call, order creation, approve URL, capture parsing and the tax
ledger all run exactly as they will in production — only PayPal's servers
are replaced.
"""
from __future__ import annotations

import json
from pathlib import Path

import httpx
import pytest
from flask import Flask

from sincor2 import billing_tax, paypal_checkout as pp
from sincor2.blueprints import checkout as checkout_mod
from sincor2.blueprints import paypal_buy

TEMPLATES = Path(__file__).resolve().parents[2] / "templates"
ORDER_ID = "ORDER-E2E-TEST"


@pytest.fixture
def e2e_app(tmp_path, monkeypatch):
    monkeypatch.setenv("PAYPAL_REST_API_ID", "e2e-cid")
    monkeypatch.setenv("PAYPAL_REST_API_SECRET", "e2e-secret")
    monkeypatch.setenv("PAYPAL_SANDBOX", "true")
    monkeypatch.setenv("SINCOR_BILLING_DB", str(tmp_path / "billing.db"))
    monkeypatch.setenv("SINCOR_TAX_ENABLED", "true")
    monkeypatch.setenv("SINCOR_IA_LOCAL_RATE", "0.01")
    monkeypatch.delenv("TAXJAR_API_KEY", raising=False)
    billing_tax.init_db()

    app = Flask(__name__, template_folder=str(TEMPLATES))
    app.secret_key = "e2e-secret"
    app.register_blueprint(checkout_mod.checkout_bp)
    app.register_blueprint(paypal_buy.paypal_buy_bp)
    app.config["TESTING"] = True
    monkeypatch.setattr(
        paypal_buy, "_store", lambda: pp.PayPalOrderStore(tmp_path / "orders.db")
    )

    state = {"amount": "0.00"}

    def handler(request: httpx.Request) -> httpx.Response:
        path = request.url.path
        if path == "/v1/oauth2/token":
            return httpx.Response(200, json={"access_token": "tok", "expires_in": 3600})
        if path == "/v2/checkout/orders" and request.method == "POST":
            body = json.loads(request.content)
            state["amount"] = body["purchase_units"][0]["amount"]["value"]
            return httpx.Response(
                201,
                json={
                    "id": ORDER_ID,
                    "status": "CREATED",
                    "links": [
                        {"rel": "approve", "href": "https://paypal.test/checkoutnow?token=" + ORDER_ID}
                    ],
                },
            )
        if path == f"/v2/checkout/orders/{ORDER_ID}/capture":
            return httpx.Response(
                200,
                json={
                    "id": ORDER_ID,
                    "status": "COMPLETED",
                    "payer": {"email_address": "buyer@example.com"},
                    "purchase_units": [
                        {
                            "payments": {
                                "captures": [
                                    {
                                        "id": "CAP-E2E",
                                        "status": "COMPLETED",
                                        "amount": {"currency_code": "USD", "value": state["amount"]},
                                    }
                                ]
                            }
                        }
                    ],
                },
            )
        return httpx.Response(404, json={"name": "NOT_FOUND", "path": path})

    real_client = httpx.Client

    class MockedClient(real_client):
        def __init__(self, *args, **kwargs):
            kwargs["transport"] = httpx.MockTransport(handler)
            super().__init__(*args, **kwargs)

    # PayPalClient constructs httpx.Client() with no transport; patch the
    # module-level reference for the duration of the test.
    monkeypatch.setattr(pp.httpx, "Client", MockedClient)
    return app, state


def _billing_form() -> dict:
    return {
        "email": "owner@e2e-buyer.com",
        "legal_business_name": "E2E Buyer LLC",
        "street_address": "100 Main St",
        "city": "Clinton",
        "state": "IA",
        "postal_code": "52732",
        "country": "US",
    }


def test_full_checkout_flow_writes_tax_ledger(e2e_app):
    app, state = e2e_app
    rid = "rail-pack-credentialing_launch"
    resource = pp.resolve_resource(rid)
    subtotal = resource["amount_cents"]
    expected_tax = round(subtotal * 0.07)  # IA 6% + Clinton 1%
    client = app.test_client()

    page = client.get(f"/checkout/{rid}")
    assert page.status_code == 200
    assert f"{subtotal / 100:.2f}" in page.get_data(as_text=True)

    submitted = client.post(f"/checkout/{rid}", data=_billing_form())
    assert submitted.status_code == 303
    assert submitted.headers["Location"] == f"/paypal/buy/{rid}"

    started = client.get(f"/paypal/buy/{rid}")
    assert started.status_code == 302
    assert f"checkoutnow?token={ORDER_ID}" in started.headers["Location"]
    assert float(state["amount"]) == pytest.approx((subtotal + expected_tax) / 100, abs=0.01)

    returned = client.get(f"/payment/paypal/return?token={ORDER_ID}")
    assert returned.status_code == 302
    assert "/payment/success" in returned.headers["Location"]

    status = client.get(f"/api/payment/paypal/status/{ORDER_ID}").get_json()
    assert status["status"] == "captured"
    assert status["capture_id"] == "CAP-E2E"

    row = billing_tax.ledger_entry(ORDER_ID)
    assert row is not None
    assert row["payment_rail"] == "paypal"
    assert row["subtotal_cents"] == subtotal
    assert row["tax_cents"] == expected_tax
    assert row["total_cents"] == subtotal + expected_tax
    assert row["tax_jurisdiction"] == "IA"


def test_replayed_return_does_not_duplicate_ledger(e2e_app):
    app, _ = e2e_app
    rid = "rail-pack-webbuilder_site"
    client = app.test_client()
    client.post(f"/checkout/{rid}", data=_billing_form())
    client.get(f"/paypal/buy/{rid}")
    client.get(f"/payment/paypal/return?token={ORDER_ID}")
    first = billing_tax.ledger_entry(ORDER_ID)
    replay = client.get(f"/payment/paypal/return?token={ORDER_ID}")
    assert replay.status_code == 302
    assert billing_tax.ledger_entry(ORDER_ID)["created_at"] == first["created_at"]


def test_every_catalog_item_has_a_working_checkout(e2e_app):
    app, _ = e2e_app
    from sincor2.plan_gate import PLAN_PRICE_CENTS
    from sincor2.rail_routes import PACK_SKUS

    client = app.test_client()
    rids = [f"rail-pack-{sku}" for sku in PACK_SKUS] + [f"rail-sub-{p}" for p in PLAN_PRICE_CENTS]
    for rid in rids:
        resp = client.get(f"/checkout/{rid}")
        assert resp.status_code == 200, rid
    unknown = client.get("/checkout/rail-pack-not-a-sku")
    assert unknown.status_code == 404

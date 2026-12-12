"""PayPal Orders v2 rail — hermetic tests, no network and no real keys."""
from __future__ import annotations

import json
import os
from pathlib import Path

import httpx
import pytest
from flask import Flask

from sincor2 import paypal_checkout as pp

TEMPLATES = Path(__file__).resolve().parents[2] / "templates"


def _client(handler):
    return pp.PayPalClient(
        client_id="cid",
        client_secret="secret",
        base_url="https://api.test",
        transport=httpx.MockTransport(handler),
    )


def test_resolve_pack_price():
    res = pp.resolve_resource("rail-pack-webbuilder_site")
    assert res["kind"] == "pack"
    assert res["amount_cents"] == 49700


def test_bare_pack_id_resolves_to_the_canonical_resource():
    """A link built from the SKU alone must not 404 on a missing prefix."""
    res = pp.resolve_resource("venom_pilot")
    assert res["resource_id"] == "rail-pack-venom_pilot"
    assert res["sku"] == "venom_pilot"
    assert res["amount_cents"] == 350000


def test_resolve_plan_price():
    res = pp.resolve_resource("rail-sub-professional")
    assert res["kind"] == "subscription"
    assert res["amount_cents"] == 99700


def test_resolve_unknown_resource():
    assert pp.resolve_resource("rail-pack-nope") is None
    assert pp.resolve_resource("rail-sub-nope") is None
    assert pp.resolve_resource("") is None


def test_default_api_is_live(monkeypatch):
    monkeypatch.delenv("PAYPAL_ENV", raising=False)
    monkeypatch.delenv("PAYPAL_SANDBOX", raising=False)
    client = pp.PayPalClient(client_id="cid", client_secret="s")
    assert client.base_url == "https://api.paypal.com"


def test_sandbox_flag_selects_sandbox(monkeypatch):
    monkeypatch.delenv("PAYPAL_ENV", raising=False)
    monkeypatch.setenv("PAYPAL_SANDBOX", "true")
    client = pp.PayPalClient(client_id="cid", client_secret="s")
    assert client.base_url == "https://api.sandbox.paypal.com"


def test_create_order_and_capture():
    def handler(request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        if url.endswith("/v1/oauth2/token"):
            return httpx.Response(200, json={"access_token": "tok", "expires_in": 3600})
        if url.endswith("/v2/checkout/orders"):
            body = json.loads(request.content)
            assert body["intent"] == "CAPTURE"
            amount = body["purchase_units"][0]["amount"]
            assert amount["value"] == "531.79"
            assert amount["breakdown"]["item_total"]["value"] == "497.00"
            assert amount["breakdown"]["tax_total"]["value"] == "34.79"
            return httpx.Response(
                201,
                json={
                    "id": "ORDER1",
                    "status": "CREATED",
                    "links": [{"rel": "approve", "href": "https://paypal.test/approve"}],
                },
            )
        if url.endswith("/v2/checkout/orders/ORDER1/capture"):
            return httpx.Response(
                201,
                json={
                    "status": "COMPLETED",
                    "payer": {"email_address": "buyer@example.com"},
                    "purchase_units": [
                        {
                            "payments": {
                                "captures": [
                                    {
                                        "id": "CAP1",
                                        "status": "COMPLETED",
                                        "amount": {"value": "531.79", "currency_code": "USD"},
                                    }
                                ]
                            }
                        }
                    ],
                },
            )
        return httpx.Response(404)

    client = _client(handler)
    order = client.create_order(
        amount_cents=49700,
        tax_cents=3479,
        description="WebBuilder Site",
        reference_id="rail-pack-webbuilder_site",
        return_url="https://getsincor.com/payment/paypal/return",
        cancel_url="https://getsincor.com/payment/paypal/cancel",
    )
    assert order["id"] == "ORDER1"
    assert order["approve_url"] == "https://paypal.test/approve"

    result = client.capture_order("ORDER1")
    assert result["ok"] is True
    assert result["amount_cents"] == 53179
    assert result["capture_id"] == "CAP1"
    assert result["payer_email"] == "buyer@example.com"


def test_no_tax_means_no_breakdown():
    seen = {}

    def handler(request: httpx.Request) -> httpx.Response:
        if str(request.url).endswith("/v1/oauth2/token"):
            return httpx.Response(200, json={"access_token": "tok", "expires_in": 3600})
        seen["body"] = json.loads(request.content)
        return httpx.Response(201, json={"id": "O0", "status": "CREATED",
                                         "links": [{"rel": "approve", "href": "https://paypal.test/a"}]})

    _client(handler).create_order(
        amount_cents=29700, description="Starter", reference_id="rail-sub-starter",
        return_url="https://x/r", cancel_url="https://x/c",
    )
    amount = seen["body"]["purchase_units"][0]["amount"]
    assert amount["value"] == "297.00"
    assert "breakdown" not in amount


def test_capture_declined_is_not_ok():
    def handler(request: httpx.Request) -> httpx.Response:
        if str(request.url).endswith("/v1/oauth2/token"):
            return httpx.Response(200, json={"access_token": "tok", "expires_in": 3600})
        return httpx.Response(201, json={"status": "DECLINED", "purchase_units": []})

    result = _client(handler).capture_order("ORDER2")
    assert result["ok"] is False


def test_store_capture_is_idempotent(tmp_path):
    store = pp.PayPalOrderStore(tmp_path / "orders.db")
    store.create("O1", "rail-pack-webbuilder_site", 49700)
    assert store.get("O1")["status"] == "created"

    assert store.mark_captured(
        "O1", capture_id="C1", payer_email="b@x.com", captured_cents=49700
    ) is True
    assert store.mark_captured(
        "O1", capture_id="C2", payer_email="b@x.com", captured_cents=49700
    ) is False

    row = store.get("O1")
    assert row["status"] == "captured"
    assert row["capture_id"] == "C1"
    assert row["tax_cents"] == 0


def test_store_records_tax(tmp_path):
    store = pp.PayPalOrderStore(tmp_path / "orders.db")
    store.create("O2", "rail-pack-webbuilder_site", 49700, tax_cents=3479)
    row = store.get("O2")
    assert row["amount_cents"] == 49700
    assert row["tax_cents"] == 3479


def test_parse_capture_amount():
    payload = {
        "status": "COMPLETED",
        "payer": {"email_address": "b@x.com"},
        "purchase_units": [
            {
                "payments": {
                    "captures": [
                        {"id": "C", "status": "COMPLETED", "amount": {"value": "1.00"}}
                    ]
                }
            }
        ],
    }
    parsed = pp.parse_capture(payload)
    assert parsed["ok"] is True
    assert parsed["amount_cents"] == 100


@pytest.fixture
def paypal_app(tmp_path, monkeypatch):
    from sincor2 import billing_tax
    from sincor2.blueprints import paypal_buy

    app = Flask(__name__, template_folder=str(TEMPLATES))
    app.secret_key = "test-secret"
    app.register_blueprint(paypal_buy.paypal_buy_bp)
    app.config["TESTING"] = True

    monkeypatch.setenv("PAYPAL_REST_API_ID", "cid")
    monkeypatch.setenv("PAYPAL_REST_API_SECRET", "secret")
    monkeypatch.setenv("SINCOR_BILLING_DB", str(tmp_path / "billing.db"))
    monkeypatch.setenv("SINCOR_IA_LOCAL_RATE", "0.01")
    monkeypatch.setenv("SINCOR_TAX_ENABLED", "true")
    monkeypatch.delenv("TAXJAR_API_KEY", raising=False)
    billing_tax.init_db()
    profile = billing_tax.save_profile(
        email="buyer@example.com",
        legal_business_name="Clinton Dental LLC",
        street_address="100 Main St",
        city="Clinton",
        state="IA",
        postal_code="52732",
    )
    monkeypatch.setattr(
        paypal_buy, "_store", lambda: pp.PayPalOrderStore(tmp_path / "orders.db")
    )
    return app, paypal_buy, monkeypatch, profile


def _client_with_profile(app, profile_id):
    client = app.test_client()
    with client.session_transaction() as sess:
        sess["billing_profile_id"] = profile_id
    return client


def test_start_route_redirects_to_paypal(paypal_app):
    app, module, monkeypatch, profile = paypal_app

    class FakeClient:
        def create_order(self, **kwargs):
            assert kwargs["amount_cents"] == 29700
            assert kwargs["tax_cents"] == 2079
            return {"id": "O9", "approve_url": "https://paypal.test/approve"}

    monkeypatch.setattr(module, "_client", lambda: FakeClient())
    resp = _client_with_profile(app, profile["id"]).get("/paypal/buy/rail-sub-starter")
    assert resp.status_code == 302
    assert resp.headers["Location"] == "https://paypal.test/approve"
    row = module._store().get("O9")
    assert row["status"] == "created"
    assert row["tax_cents"] == 2079
    assert row["billing_profile_id"] == profile["id"]
    assert row["tax_jurisdiction"] == "IA"


def test_start_route_without_profile_redirects_to_checkout(paypal_app):
    app, _, _, _ = paypal_app
    resp = app.test_client().get("/paypal/buy/rail-pack-webbuilder_site")
    assert resp.status_code == 303
    assert resp.headers["Location"] == "/checkout/rail-pack-webbuilder_site"


def test_start_route_unconfigured_is_503(paypal_app):
    app, _, monkeypatch, _ = paypal_app
    monkeypatch.delenv("PAYPAL_REST_API_ID", raising=False)
    monkeypatch.delenv("PAYPAL_REST_API_SECRET", raising=False)
    resp = app.test_client().get("/paypal/buy/rail-pack-webbuilder_site")
    assert resp.status_code == 503


@pytest.fixture(scope="module")
def mvp_app_obj(tmp_path_factory):
    """The production app railway_start.py loads, with hermetic stores."""
    tmp = tmp_path_factory.mktemp("mvp-paypal")
    os.environ["ORDERS_DB_PATH"] = str(tmp / "orders.db")
    os.environ["SINCOR_REVENUE_DB"] = str(tmp / "revenue.db")
    os.environ["SINCOR_DATA_DIR"] = str(tmp / "data")
    from sincor2.mvp_app import app as mvp

    mvp.config["TESTING"] = True
    mvp.config["SERVER_NAME"] = None
    return mvp


def test_buy_page_shows_paypal_links_when_configured(mvp_app_obj, monkeypatch):
    monkeypatch.setenv("PAYPAL_REST_API_ID", "cid")
    monkeypatch.setenv("PAYPAL_REST_API_SECRET", "secret")
    html = mvp_app_obj.test_client().get("/buy").get_data(as_text=True)
    assert "/checkout/rail-pack-webbuilder_site" in html
    assert "PayPal or USDC on Base" in html


def test_buy_page_hides_paypal_links_when_unconfigured(mvp_app_obj, monkeypatch):
    monkeypatch.delenv("PAYPAL_REST_API_ID", raising=False)
    monkeypatch.delenv("PAYPAL_REST_API_SECRET", raising=False)
    html = mvp_app_obj.test_client().get("/buy").get_data(as_text=True)
    assert "/checkout/" not in html
    assert "USDC on Base" in html


def test_buy_page_shows_sales_tax_note_when_configured(mvp_app_obj, monkeypatch):
    monkeypatch.setenv("SINCOR_TAX_RATE", "0.07")
    monkeypatch.setenv("SINCOR_TAX_ENABLED", "true")
    html = mvp_app_obj.test_client().get("/buy").get_data(as_text=True)
    assert "Iowa sales tax" in html
    assert "local option rate" in html
    assert "exemption certificate" in html


def test_safe_reason_exposes_only_paypal_error_identity(monkeypatch):
    from sincor2.blueprints import paypal_buy

    monkeypatch.setenv("PAYPAL_ENV", "sandbox")
    exc = RuntimeError(
        'token 401: {"name":"AUTHENTICATION_FAILURE","message":"bad","debug_id":"dbg123"}'
    )
    reason = paypal_buy._safe_paypal_reason(exc)
    assert "AUTHENTICATION_FAILURE" in reason
    assert "mode=sandbox" in reason
    assert "dbg123" in reason
    assert "token 401" not in reason
    assert "detail: bad" in reason


def test_safe_reason_redacts_credentials(monkeypatch):
    from sincor2.blueprints import paypal_buy

    monkeypatch.setenv("PAYPAL_ENV", "live")
    monkeypatch.setenv("PAYPAL_REST_API_ID", "cid-should-not-leak")
    monkeypatch.setenv("PAYPAL_REST_API_SECRET", "secret-should-not-leak")
    exc = RuntimeError("Illegal header value b'Basic cid-should-not-leak:secret-should-not-leak'")
    reason = paypal_buy._safe_paypal_reason(exc)
    assert "cid-should-not-leak" not in reason
    assert "secret-should-not-leak" not in reason
    assert "[redacted]" in reason

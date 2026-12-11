"""Loop scope: legacy GET /api/orders/<email> disclosed any customer's
orders — including delivery_url — to anonymous callers.

Finding (seat-1 independent review, 2026-12-10, of main @ bad60f61b):
src/sincor2/app.py get_customer_orders had no authentication at all;
anyone who knew a customer email received order_id, product_name,
amount, created_at, delivery_status and delivery_url for every order
that customer had in the in-process fulfillment store. The production
billing-blueprint copy was identity-gated in AUDIT P1 finding 2; this
legacy copy was not.

Fixed contract (mirrors billing.py, hardened per seat 1):
  * no usable credential -> 401, no order data;
  * ACCESS JWT (Bearer or access_token cookie) whose sub equals the
    requested email (normalized, case-insensitive) -> 200, own orders;
  * a valid credential naming someone else -> 403, no order data;
  * refresh tokens are NOT accepted (explicit type == 'access' check);
  * admin via _legacy_admin_request_ok (admin session / admin-role JWT
    with full-match sub / X-Admin-Key header only) -> 200, any email;
  * identity is never taken from query args, body, or custom headers;
  * malformed or non-ASCII path emails -> 400, never 500, never data;
  * auth runs before the fulfillment-availability 503 and before
    email validation, so status codes oracle nothing to anon callers.

Every attack test here fails on the pre-fix tree (anonymous 200 with
data) and passes on the fixed tree.
"""
from __future__ import annotations

import os
from datetime import timedelta

import pytest

VICTIM = "victim@example.com"
VICTIM_STORED = "Victim@Example.com"  # stored case differs on purpose
OTHER = "other@example.com"
CANARY_ORDER = "ORD-CANARY-1"
CANARY_URL = "/download/report/ORD-CANARY-1.pdf"
OTHER_ORDER = "ORD-OTHER-1"


@pytest.fixture
def seeded_orders():
    from sincor2 import app as app_module
    from sincor2.order_fulfillment import DeliveryStatus, Order, OrderType

    assert app_module.FULFILLMENT_AVAILABLE, "fulfillment system must load"
    store = app_module.fulfillment_system.orders
    store[CANARY_ORDER] = Order(
        order_id=CANARY_ORDER,
        customer_email=VICTIM_STORED,
        product_name="SEAL Pilot",
        amount=3500.0,
        order_type=OrderType.BI_REPORT,
        payment_id="pay_canary",
        created_at="2026-12-01T00:00:00",
        delivery_status=DeliveryStatus.DELIVERED,
        delivery_url=CANARY_URL,
    )
    store[OTHER_ORDER] = Order(
        order_id=OTHER_ORDER,
        customer_email=OTHER,
        product_name="VENOM Scan",
        amount=9500.0,
        order_type=OrderType.ONE_TIME,
        payment_id="pay_other",
        created_at="2026-12-02T00:00:00",
        delivery_status=DeliveryStatus.DELIVERED,
        delivery_url="/download/report/ORD-OTHER-1.pdf",
    )
    yield store
    store.pop(CANARY_ORDER, None)
    store.pop(OTHER_ORDER, None)


def _access_token(app, identity, **claims):
    from flask_jwt_extended import create_access_token

    with app.app_context():
        return create_access_token(
            identity=identity, additional_claims=claims or None
        )


def _assert_no_victim_data(response):
    body = response.get_data(as_text=True)
    assert CANARY_ORDER not in body
    assert CANARY_URL not in body
    assert "SEAL Pilot" not in body


# ---------------------------------------------------------------------------
# Anonymous / unusable credentials: 401 and nothing leaks
# ---------------------------------------------------------------------------

def test_anonymous_refused(client, seeded_orders):
    r = client.get(f"/api/orders/{VICTIM}")
    assert r.status_code == 401
    _assert_no_victim_data(r)


def test_garbage_bearer_refused(client, seeded_orders):
    r = client.get(
        f"/api/orders/{VICTIM}", headers={"Authorization": "Bearer not-a-token"}
    )
    assert r.status_code == 401
    _assert_no_victim_data(r)


def test_expired_token_refused(client, app, seeded_orders):
    from flask_jwt_extended import create_access_token

    with app.app_context():
        token = create_access_token(
            identity=VICTIM, expires_delta=timedelta(minutes=-5)
        )
    r = client.get(
        f"/api/orders/{VICTIM}", headers={"Authorization": f"Bearer {token}"}
    )
    assert r.status_code == 401
    _assert_no_victim_data(r)


def test_query_arg_identity_not_accepted(client, seeded_orders):
    # Self-asserted identity via query string must authenticate nothing.
    r = client.get(f"/api/orders/{VICTIM}?email={VICTIM}")
    assert r.status_code == 401
    _assert_no_victim_data(r)


def test_custom_header_identity_not_accepted(client, seeded_orders):
    r = client.get(
        f"/api/orders/{VICTIM}", headers={"X-User-Email": VICTIM}
    )
    assert r.status_code == 401
    _assert_no_victim_data(r)


def test_admin_key_in_query_not_accepted(client, seeded_orders):
    r = client.get(
        f"/api/orders/{VICTIM}?admin_key={os.environ['ADMIN_PASSWORD']}"
    )
    assert r.status_code == 401
    _assert_no_victim_data(r)


def test_wrong_admin_key_refused(client, seeded_orders):
    r = client.get(
        f"/api/orders/{VICTIM}", headers={"X-Admin-Key": "not-the-password"}
    )
    assert r.status_code == 401
    _assert_no_victim_data(r)


# ---------------------------------------------------------------------------
# Customer leg: owner only, access tokens only
# ---------------------------------------------------------------------------

def test_owner_bearer_gets_own_orders(client, app, seeded_orders):
    token = _access_token(app, VICTIM)
    r = client.get(
        f"/api/orders/{VICTIM}", headers={"Authorization": f"Bearer {token}"}
    )
    assert r.status_code == 200
    body = r.get_data(as_text=True)
    assert CANARY_ORDER in body
    assert CANARY_URL in body
    assert OTHER_ORDER not in body  # exactly the owner's orders


def test_owner_cookie_token_gets_own_orders(client, app, seeded_orders):
    token = _access_token(app, VICTIM)
    client.set_cookie("access_token", token)
    r = client.get(f"/api/orders/{VICTIM}")
    assert r.status_code == 200
    assert CANARY_ORDER in r.get_data(as_text=True)


def test_owner_match_is_case_insensitive(client, app, seeded_orders):
    # sub and path in yet another case; the stored email is mixed case.
    token = _access_token(app, "VICTIM@EXAMPLE.COM")
    r = client.get(
        "/api/orders/Victim@example.com",
        headers={"Authorization": f"Bearer {token}"},
    )
    assert r.status_code == 200
    assert CANARY_ORDER in r.get_data(as_text=True)


def test_other_customer_forbidden(client, app, seeded_orders):
    token = _access_token(app, OTHER)
    r = client.get(
        f"/api/orders/{VICTIM}", headers={"Authorization": f"Bearer {token}"}
    )
    assert r.status_code == 403
    _assert_no_victim_data(r)


def test_refresh_token_rejected(client, app, seeded_orders):
    from flask_jwt_extended import create_refresh_token

    with app.app_context():
        token = create_refresh_token(identity=VICTIM)
    r = client.get(
        f"/api/orders/{VICTIM}", headers={"Authorization": f"Bearer {token}"}
    )
    assert r.status_code in (401, 403)
    _assert_no_victim_data(r)


def test_local_part_admin_spoof_not_admin(client, app, seeded_orders):
    # sub "<ADMIN_USERNAME>@attacker.example" must not count as admin.
    token = _access_token(app, f"{os.environ['ADMIN_USERNAME']}@attacker.example")
    r = client.get(
        f"/api/orders/{VICTIM}", headers={"Authorization": f"Bearer {token}"}
    )
    assert r.status_code == 403
    _assert_no_victim_data(r)


def test_session_user_email_owner(client, seeded_orders):
    with client.session_transaction() as sess:
        sess["user_email"] = VICTIM
    r = client.get(f"/api/orders/{VICTIM}")
    assert r.status_code == 200
    assert CANARY_ORDER in r.get_data(as_text=True)


def test_nonexistent_email_indistinguishable_to_non_owner(
    client, app, seeded_orders
):
    token = _access_token(app, OTHER)
    headers = {"Authorization": f"Bearer {token}"}
    r_existing = client.get(f"/api/orders/{VICTIM}", headers=headers)
    r_ghost = client.get("/api/orders/ghost@example.com", headers=headers)
    assert r_existing.status_code == r_ghost.status_code == 403
    assert set(r_existing.get_json()) == set(r_ghost.get_json())


# ---------------------------------------------------------------------------
# Admin leg: any email, through each credential shape
# ---------------------------------------------------------------------------

def test_admin_header_key_any_email(client, seeded_orders):
    r = client.get(
        f"/api/orders/{VICTIM}",
        headers={"X-Admin-Key": os.environ["ADMIN_PASSWORD"]},
    )
    assert r.status_code == 200
    assert CANARY_ORDER in r.get_data(as_text=True)


def test_admin_role_jwt_any_email(client, app, seeded_orders):
    token = _access_token(
        app, os.environ["ADMIN_USERNAME"], role="admin"
    )
    r = client.get(
        f"/api/orders/{OTHER}", headers={"Authorization": f"Bearer {token}"}
    )
    assert r.status_code == 200
    assert OTHER_ORDER in r.get_data(as_text=True)


def test_admin_session_any_email(client, seeded_orders):
    with client.session_transaction() as sess:
        sess["is_admin"] = True
        sess["admin_username"] = os.environ["ADMIN_USERNAME"]
    r = client.get(f"/api/orders/{VICTIM}")
    assert r.status_code == 200
    assert CANARY_ORDER in r.get_data(as_text=True)


# ---------------------------------------------------------------------------
# Malformed / encoded path segments: never 500, never data
# ---------------------------------------------------------------------------

def test_malformed_email_400_for_admin(client, seeded_orders):
    r = client.get(
        "/api/orders/not-an-email",
        headers={"X-Admin-Key": os.environ["ADMIN_PASSWORD"]},
    )
    assert r.status_code == 400


def test_non_ascii_email_never_500(client, seeded_orders):
    r = client.get(
        "/api/orders/%C3%A9tudiant@example.com",
        headers={"X-Admin-Key": os.environ["ADMIN_PASSWORD"]},
    )
    assert r.status_code in (400, 401, 403)
    _assert_no_victim_data(r)


def test_encoded_slash_never_data(client, seeded_orders):
    r = client.get(f"/api/orders/{VICTIM}%2Fevil@example.com")
    assert r.status_code in (400, 401, 403, 404)
    _assert_no_victim_data(r)


# ---------------------------------------------------------------------------
# Seat-2 re-review findings (fix round 2): token-type and Unicode traps
# ---------------------------------------------------------------------------

def test_typeless_token_rejected(client, seeded_orders):
    # flask_jwt_extended.decode_token() defaults a MISSING 'type' claim
    # to 'access'; the fix must read the RAW claim. A hand-crafted,
    # correctly-signed JWT with no 'type' at all is not an access token.
    import time

    import jwt as pyjwt

    now = int(time.time())
    token = pyjwt.encode(
        {"sub": VICTIM, "iat": now, "exp": now + 3600, "jti": "typeless-1"},
        os.environ["JWT_SECRET_KEY"],
        algorithm="HS256",
    )
    r = client.get(
        f"/api/orders/{VICTIM}", headers={"Authorization": f"Bearer {token}"}
    )
    assert r.status_code in (401, 403)
    _assert_no_victim_data(r)


def test_refresh_token_with_admin_role_is_not_admin(client, app, seeded_orders):
    # A refresh token must never authenticate, even carrying role=admin.
    from flask_jwt_extended import create_refresh_token

    with app.app_context():
        token = create_refresh_token(
            identity=os.environ["ADMIN_USERNAME"],
            additional_claims={"role": "admin"},
        )
    r = client.get(
        f"/api/orders/{VICTIM}", headers={"Authorization": f"Bearer {token}"}
    )
    assert r.status_code in (401, 403)
    _assert_no_victim_data(r)


def test_kelvin_sign_store_spelling_does_not_collide(client, app, seeded_orders):
    # U+212A KELVIN SIGN lowercases to ASCII 'k' under str.lower(); an
    # order stored under the confusable spelling must NOT be returned
    # to the authenticated owner of the ASCII spelling.
    from sincor2 import app as app_module
    from sincor2.order_fulfillment import DeliveryStatus, Order, OrderType

    kelvin_email = "mar\u212a@example.com"
    app_module.fulfillment_system.orders["ORD-KELVIN-1"] = Order(
        order_id="ORD-KELVIN-1",
        customer_email=kelvin_email,
        product_name="Kelvin Product",
        amount=1.0,
        order_type=OrderType.ONE_TIME,
        payment_id="pay_kelvin",
        created_at="2026-12-03T00:00:00",
        delivery_status=DeliveryStatus.DELIVERED,
        delivery_url="/download/report/ORD-KELVIN-1.pdf",
    )
    try:
        token = _access_token(app, "mark@example.com")
        r = client.get(
            "/api/orders/mark@example.com",
            headers={"Authorization": f"Bearer {token}"},
        )
        assert r.status_code == 200
        body = r.get_data(as_text=True)
        assert "ORD-KELVIN-1" not in body
        assert "Kelvin Product" not in body
    finally:
        app_module.fulfillment_system.orders.pop("ORD-KELVIN-1", None)


# ---------------------------------------------------------------------------
# Ordering: auth precedes the fulfillment-availability branch
# ---------------------------------------------------------------------------

def test_auth_precedes_503(client, monkeypatch, seeded_orders):
    from sincor2 import app as app_module

    monkeypatch.setattr(app_module, "FULFILLMENT_AVAILABLE", False)
    r_anon = client.get(f"/api/orders/{VICTIM}")
    assert r_anon.status_code == 401  # not 503: no state oracle for anon
    r_admin = client.get(
        f"/api/orders/{VICTIM}",
        headers={"X-Admin-Key": os.environ["ADMIN_PASSWORD"]},
    )
    assert r_admin.status_code == 503

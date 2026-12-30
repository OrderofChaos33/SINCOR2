"""Token-type confusion (review-fix loop, admin-identity scope, NEW HIGH):
``_request_jwt_identity`` and ``_check_admin_token`` in mvp_app.py used
flask_jwt_extended.decode_token with NO type check. decode_token verifies
the signature but not the token type, so a correctly-signed REFRESH token
— minted for every real login (auth_system.py create_tokens / admin
login) — was accepted as an ACCESS token:

  * refresh token, sub=<admin>          -> 200 on GET /api/orders/<victim>
  * refresh token, sub=<owner>          -> 200 on GET /api/orders/<owner>
    (pre-fix status in both cases; post-fix the helper resolves no
    identity, so the route answers 401 Authentication required)
  * refresh token, sub=<admin> role=admin -> admin gate passed
    (_check_admin_token, e.g. GET /api/waitlist/stats)
  * hand-signed TYPELESS token, sub=<admin> -> accepted as access token

The fix fails closed in both helpers unless the decoded token's ``type``
claim is exactly ``'access'``. These tests pin that: refresh/typeless
tokens are rejected even when the identity (and role) would otherwise
pass, and genuine access tokens still pass — proving the TYPE, not the
identity, is the gate.
"""
from __future__ import annotations

import os
import time
import types
import uuid

import pytest


@pytest.fixture()
def mvp_client():
    from sincor2.mvp_app import app as mvp_app

    mvp_app.config["TESTING"] = True
    return mvp_app.test_client()


def _admin_identity():
    return os.environ.get("ADMIN_USERNAME") or "admin"


def _access(identity, **claims):
    from flask_jwt_extended import create_access_token

    from sincor2.mvp_app import app as mvp_app

    with mvp_app.app_context():
        return create_access_token(identity=identity, additional_claims=claims or None)


def _refresh(identity, **claims):
    from flask_jwt_extended import create_refresh_token

    from sincor2.mvp_app import app as mvp_app

    with mvp_app.app_context():
        return create_refresh_token(identity=identity, additional_claims=claims or None)


def _typeless(identity, **claims):
    """Hand-sign a JWT with NO ``type`` claim, using the app's secret."""
    import jwt as pyjwt

    now = int(time.time())
    payload = {
        "sub": identity,
        "iat": now,
        "nbf": now,
        "exp": now + 3600,
        "jti": str(uuid.uuid4()),
        **claims,
    }
    assert "type" not in payload
    secret = os.environ.get("JWT_SECRET_KEY") or ""
    return pyjwt.encode(payload, secret, algorithm="HS256")


def _bearer(token):
    return {"Authorization": f"Bearer {token}"}


# ---------------------------------------------------------------------------
# _request_jwt_identity path: GET /api/orders/<email>
# ---------------------------------------------------------------------------


def test_refresh_token_admin_rejected_on_victim_orders(mvp_client):
    token = _refresh(_admin_identity())
    r = mvp_client.get("/api/orders/victim@example.com", headers=_bearer(token))
    assert r.status_code == 401, r.status_code


def test_refresh_token_owner_rejected_on_own_orders(mvp_client):
    # Identity MATCHES the requested email, so only the token type can
    # be doing the rejecting — this proves type, not identity, is the gate.
    token = _refresh("owner@example.com")
    r = mvp_client.get("/api/orders/owner@example.com", headers=_bearer(token))
    assert r.status_code == 401, r.status_code


def test_typeless_token_admin_rejected_on_victim_orders(mvp_client):
    token = _typeless(_admin_identity())
    r = mvp_client.get("/api/orders/victim@example.com", headers=_bearer(token))
    assert r.status_code == 401, r.status_code


def test_access_token_admin_still_allowed_on_orders(mvp_client):
    token = _access(_admin_identity())
    r = mvp_client.get("/api/orders/victim@example.com", headers=_bearer(token))
    assert r.status_code == 200, r.status_code


def test_access_token_owner_still_allowed_on_own_orders(mvp_client):
    token = _access("owner@example.com")
    r = mvp_client.get("/api/orders/owner@example.com", headers=_bearer(token))
    assert r.status_code == 200, r.status_code


# ---------------------------------------------------------------------------
# _check_admin_token path: unit calls + GET /api/waitlist/stats gate
# ---------------------------------------------------------------------------


def _fake_req(token):
    return types.SimpleNamespace(
        headers={"Authorization": f"Bearer {token}"},
        cookies={},
    )


def _check(token):
    # decode_token needs an application context; the route path always
    # has one, so the direct unit calls supply it explicitly.
    from sincor2.mvp_app import _check_admin_token
    from sincor2.mvp_app import app as mvp_app

    with mvp_app.app_context():
        return _check_admin_token(_fake_req(token))


def test_check_admin_token_rejects_refresh_with_admin_role():
    token = _refresh(_admin_identity(), role="admin")
    assert _check(token) is False


def test_check_admin_token_rejects_typeless_with_admin_role():
    token = _typeless(_admin_identity(), role="admin")
    assert _check(token) is False


def test_check_admin_token_still_accepts_access_with_admin_role():
    token = _access(_admin_identity(), role="admin")
    assert _check(token) is True


def test_refresh_token_admin_role_rejected_on_waitlist_stats(mvp_client):
    token = _refresh(_admin_identity(), role="admin")
    r = mvp_client.get("/api/waitlist/stats", headers=_bearer(token))
    assert r.status_code == 401, r.status_code
    assert "total_signups" not in r.get_data(as_text=True)


def test_access_token_admin_role_not_rejected_on_waitlist_stats(mvp_client):
    token = _access(_admin_identity(), role="admin")
    r = mvp_client.get("/api/waitlist/stats", headers=_bearer(token))
    # Passes the admin gate: the handler may answer 200 (or 503 if the
    # manager is unavailable in this harness) but never the gate's 401.
    assert r.status_code != 401, r.status_code

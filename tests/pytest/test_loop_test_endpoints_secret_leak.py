"""Loop scope: legacy /api/test/* diagnostics leaked secret material.

Finding (queued from the D-01 cycle-2 review, scoped 2026-12-10):
GET /api/test/environment, /api/test/paypal and /api/test/google in
sincor2.app were reachable anonymously (rate-limit only) and returned:

  * /api/test/environment — for each of 18 variables (SECRET_KEY,
    JWT_SECRET_KEY, ADMIN_PASSWORD, PAYPAL_REST_API_SECRET,
    GOOGLE_OAUTH_CLIENT_SECRET, SQUARE_APP_SECRET, TWILO_AUTH,
    ANTHROPIC_API_KEY, ...): a 15-char preview of the value plus its
    exact length.
  * /api/test/paypal — a 10-char preview of the PayPal client id.
  * /api/test/google — 10-char previews of both Google API keys.

Fixed contract:
  * all three routes sit behind the legacy admin gate
    (_legacy_admin_request_ok, via _test_routes_admin_gate):
    anonymous, wrong-key, body-key and role-less-JWT requests get 401;
  * even for an authenticated admin the responses carry NO
    secret-derived data: no preview, no length, no value fragment —
    presence/format booleans only.

Every test here fails on the pre-fix tree (anonymous 200 with previews)
and passes on the fixed tree.
"""
from __future__ import annotations

import os

import pytest

PATHS = [
    "/api/test/environment",
    "/api/test/paypal",
    "/api/test/google",
]

# Distinctive secret values: if any fragment of one appears in a
# response body, secret material leaked.
CANARY_SECRETS = {
    "SECRET_KEY": "CANARYSECRETKEY-0123456789abcdef-UNIQUE",
    "JWT_SECRET_KEY": "CANARYJWTSECRET-0123456789abcdef-UNIQUE",
    "ADMIN_PASSWORD": "CANARYADMINPASS-0123456789abcdef-UNIQUE",
    "PAYPAL_REST_API_ID": "CANARYPAYPALID-0123456789abcdef",
    "PAYPAL_REST_API_SECRET": "CANARYPAYPALSECRET-0123456789abcdef",
    "GOOGLE_API_KEY": "CANARYGOOGLEKEY-0123456789abcdef",
    "GOOGLE_PLACES_API_KEY": "CANARYPLACESKEY-0123456789abcdef",
    "GOOGLE_OAUTH_CLIENT_SECRET": "CANARYOAUTHSECRET-0123456789abcdef",
    "ANTHROPIC_API_KEY": "CANARYANTHROPIC-0123456789abcdef",
}


@pytest.fixture
def canary_env(monkeypatch):
    for name, value in CANARY_SECRETS.items():
        monkeypatch.setenv(name, value)
    monkeypatch.setenv("ADMIN_USERNAME", "admin")
    return CANARY_SECRETS


def _admin_pw() -> str:
    return CANARY_SECRETS["ADMIN_PASSWORD"]


def _assert_no_secret_material(response):
    body = response.get_data(as_text=True)
    for value in CANARY_SECRETS.values():
        # No full value and no usable prefix fragment of any secret.
        assert value not in body
        assert value[:10] not in body
        assert value[:15] not in body
    assert "preview" not in body
    assert '"length"' not in body


# ---------------------------------------------------------------------------
# Anonymous and non-admin access: refused, and nothing leaks in the refusal
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("path", PATHS)
def test_anonymous_refused(client, canary_env, path):
    r = client.get(path)
    assert r.status_code == 401, path
    _assert_no_secret_material(r)


@pytest.mark.parametrize("path", PATHS)
def test_wrong_admin_key_refused(client, canary_env, path):
    r = client.get(path, headers={"X-Admin-Key": "not-the-admin-password"})
    assert r.status_code == 401, path
    _assert_no_secret_material(r)


@pytest.mark.parametrize("path", PATHS)
def test_body_admin_key_refused(client, canary_env, path):
    # The retired secret-in-body shape must authenticate nothing.
    r = client.get(path, json={"admin_key": _admin_pw()})
    assert r.status_code == 401, path
    _assert_no_secret_material(r)


@pytest.mark.parametrize("path", PATHS)
def test_roleless_jwt_refused(client, app, canary_env, path):
    from flask_jwt_extended import create_access_token

    with app.app_context():
        token = create_access_token(identity="admin")
    r = client.get(path, headers={"Authorization": f"Bearer {token}"})
    assert r.status_code == 401, path
    _assert_no_secret_material(r)


@pytest.mark.parametrize("path", PATHS)
def test_non_ascii_admin_key_refused_not_500(client, canary_env, path):
    r = client.get(path, headers={"X-Admin-Key": _admin_pw() + "ü"})
    assert r.status_code == 401, path


# ---------------------------------------------------------------------------
# Positive controls: the real admin still gets diagnostics — redacted ones
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("path", PATHS)
def test_admin_header_key_ok_and_redacted(client, canary_env, path):
    r = client.get(path, headers={"X-Admin-Key": _admin_pw()})
    assert r.status_code == 200, path
    _assert_no_secret_material(r)


def test_admin_environment_shape_is_booleans_only(client, canary_env):
    r = client.get(
        "/api/test/environment", headers={"X-Admin-Key": _admin_pw()}
    )
    assert r.status_code == 200
    payload = r.get_json()
    detailed = payload["detailed_results"]
    assert detailed["SECRET_KEY"] == {"configured": True, "valid_format": True}
    assert detailed["ADMIN_PASSWORD"]["configured"] is True
    assert payload["configured_count"] >= 9


def test_admin_role_jwt_ok(client, app, canary_env):
    from flask_jwt_extended import create_access_token

    with app.app_context():
        token = create_access_token(
            identity="admin", additional_claims={"role": "admin"}
        )
    r = client.get(
        "/api/test/paypal", headers={"Authorization": f"Bearer {token}"}
    )
    assert r.status_code == 200
    _assert_no_secret_material(r)


def test_admin_session_ok(client, canary_env):
    with client.session_transaction() as sess:
        sess["is_admin"] = True
        sess["admin_username"] = "admin"
    r = client.get("/api/test/google")
    assert r.status_code == 200
    _assert_no_secret_material(r)


# ---------------------------------------------------------------------------
# Seat-1 re-review criteria: short-secret case + route-table coverage
# ---------------------------------------------------------------------------

SHORT_SECRETS = {
    "SECRET_KEY": "shortSK-123",
    "ADMIN_PASSWORD": "tinyPW-4567",
    "PAYPAL_REST_API_SECRET": "ppShort-890",
}


@pytest.mark.parametrize("path", PATHS)
def test_short_secret_never_disclosed(client, monkeypatch, path):
    # On the old code a value of <=15 chars was returned IN FULL as the
    # "preview". A short sentinel must appear nowhere in any response,
    # anonymous or admin.
    for name, value in SHORT_SECRETS.items():
        monkeypatch.setenv(name, value)
    monkeypatch.setenv("ADMIN_USERNAME", "admin")

    r = client.get(path)
    assert r.status_code == 401, path
    body = r.get_data(as_text=True)
    for value in SHORT_SECRETS.values():
        assert value not in body

    r = client.get(path, headers={"X-Admin-Key": SHORT_SECRETS["ADMIN_PASSWORD"]})
    assert r.status_code == 200, path
    body = r.get_data(as_text=True)
    for value in SHORT_SECRETS.values():
        assert value not in body


def test_every_api_test_route_is_gated(client, app):
    # Route-table coverage: enumerate every /api/test/* rule in the
    # legacy app's URL map and assert each refuses anonymous access,
    # so a future test route cannot silently reintroduce the class.
    rules = sorted(
        {
            rule.rule
            for rule in app.url_map.iter_rules()
            if rule.rule.startswith("/api/test/") and "GET" in (rule.methods or set())
        }
    )
    assert rules == [
        "/api/test/environment",
        "/api/test/google",
        "/api/test/paypal",
    ]
    for rule in rules:
        r = client.get(rule)
        assert r.status_code == 401, rule


def test_health_stays_public(client):
    # Collateral control: intentionally public routes are unaffected.
    r = client.get("/health")
    assert r.status_code == 200

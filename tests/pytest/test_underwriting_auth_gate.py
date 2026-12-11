"""Outside review (2026-12-10) P5: the underwriting blueprint was
mounted on the production app with NO auth — anyone could register
agents, underwrite/settle/revoke mandates, revoke agents, and read
settlement receipts. The write + receipt surface now requires an
admin credential (admin session, admin JWT with role claim, or the
X-Admin-Key header — the same three credentials as the waitlist
stats gate). Public surfaces (health, demo funnel, trust-stack
document) stay open.
"""
from __future__ import annotations

import os

import pytest


@pytest.fixture()
def mvp_client():
    from sincor2.mvp_app import app as mvp_app

    mvp_app.config["TESTING"] = True
    return mvp_app.test_client()


GATED = [
    ("post", "/v1/agents/register"),
    ("post", "/v1/mandates/underwrite"),
    ("post", "/v1/mandates/env-1/settle"),
    ("post", "/v1/mandates/env-1/revoke"),
    ("post", "/v1/agents/agent-1/revoke"),
    ("get", "/v1/receipts"),
    ("get", "/v1/receipts/rcpt-1"),
]


@pytest.mark.parametrize("method,path", GATED)
def test_underwriting_writes_reject_anonymous(mvp_client, method, path):
    r = getattr(mvp_client, method)(path, json={})
    assert r.status_code == 401, (method, path, r.status_code)


@pytest.mark.parametrize("method,path", GATED)
def test_underwriting_writes_accept_admin_key(mvp_client, method, path):
    r = getattr(mvp_client, method)(
        path, json={}, headers={"X-Admin-Key": os.environ["ADMIN_PASSWORD"]}
    )
    assert r.status_code != 401, (method, path, r.status_code)


def test_nonascii_session_username_fails_closed_not_500(mvp_client):
    # Independent re-review (2026-12-10) LOW: hmac.compare_digest on a
    # non-ASCII session username raised TypeError -> 500 instead of a
    # fail-closed 401.
    with mvp_client.session_transaction() as sess:
        sess["is_admin"] = True
        sess["admin_username"] = "ádmin"
    r = mvp_client.get("/v1/receipts")
    assert r.status_code == 401, r.status_code


def test_path_gate_covers_trailing_slash_variants():
    # Independent re-review (2026-12-10) LOW: the gate matched the raw
    # path, so slash variants of the exact-match routes matched
    # neither pattern; safety rested on Flask strict_slashes alone.
    from sincor2.underwriting.blueprint import _path_is_gated

    assert _path_is_gated("/v1/agents/register/")
    assert _path_is_gated("/v1/agents/agent-1/revoke/")
    assert _path_is_gated("/v1/receipts/")
    assert not _path_is_gated("/v1/underwriting/health")


def test_underwriting_health_stays_public(mvp_client):
    r = mvp_client.get("/v1/underwriting/health")
    assert r.status_code == 200, r.status_code


def test_trust_stack_stays_public(mvp_client):
    r = mvp_client.get("/.well-known/trust-stack.json")
    assert r.status_code == 200, r.status_code


def _admin_tokens(mvp_client):
    from sincor2.mvp_app import app as mvp_app

    with mvp_app.app_context():
        from flask_jwt_extended import create_access_token, create_refresh_token

        claims = {"role": "admin"}
        access = create_access_token(identity=os.environ["ADMIN_USERNAME"], additional_claims=claims)
        refresh = create_refresh_token(identity=os.environ["ADMIN_USERNAME"], additional_claims=claims)
    return access, refresh


def test_refresh_token_with_admin_role_rejected_http(mvp_client):
    # Re-check LOW-1 (2026-12-10): _is_admin_request never checked the
    # JWT type claim, so a refresh token minted with role=admin was
    # accepted at HTTP level. Only access tokens may satisfy the gate.
    access, refresh = _admin_tokens(mvp_client)
    r = mvp_client.get("/v1/receipts", headers={"Authorization": f"Bearer {refresh}"})
    assert r.status_code == 401, r.status_code
    r = mvp_client.get("/v1/receipts", headers={"Authorization": f"Bearer {access}"})
    assert r.status_code != 401, r.status_code


def test_trailing_slash_gated_at_http_level(mvp_client):
    # Re-check LOW-2 (2026-12-10): the path-fallback gate was dead code
    # over HTTP — anon GET /v1/receipts/ returned 404 (no handler ran,
    # but the gate itself never fired). Gated routes now resolve with
    # strict_slashes=False so the gate answers 401 itself, and an
    # admin credential reaches the handler.
    r = mvp_client.get("/v1/receipts/")
    assert r.status_code == 401, r.status_code
    r = mvp_client.post("/v1/agents/register/", json={})
    assert r.status_code == 401, r.status_code
    r = mvp_client.get(
        "/v1/receipts/", headers={"X-Admin-Key": os.environ["ADMIN_PASSWORD"]}
    )
    assert r.status_code != 401, r.status_code

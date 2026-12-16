"""Outside review (2026-12-10) P1: _is_admin_identity matched the
ADMIN_USERNAME against the email LOCAL PART, so a JWT whose identity
was 'admin@attacker.example' was treated as the platform admin by
GET /api/orders/<email> and POST /api/cancel-subscription
(billing.py). The fix compares the FULL identity exactly. The
local-part expansion stays only in _admin_credentials_match, where
the password is checked as well.
"""
from __future__ import annotations

import os

import pytest


@pytest.fixture()
def mvp_client():
    from sincor2.mvp_app import app as mvp_app

    mvp_app.config["TESTING"] = True
    return mvp_app.test_client()


def _is_admin(identifier):
    from sincor2.mvp_app import _is_admin_identity

    return _is_admin_identity(identifier)


def test_exact_admin_identity_matches():
    expected = (os.environ.get("ADMIN_USERNAME") or "admin")
    assert _is_admin(expected) is True
    assert _is_admin("  " + expected.upper() + " ") is True


def test_email_with_admin_local_part_is_not_admin():
    assert _is_admin("admin@attacker.example") is False
    assert _is_admin("admin@evil.com") is False


def test_other_identities_are_not_admin():
    assert _is_admin("user@example.com") is False
    assert _is_admin("") is False
    assert _is_admin(None) is False


def test_non_string_identities_fail_closed_not_raise():
    # Re-check 2026-12-12 Seat 2 LOW: truthy non-string identifiers
    # (int/list/dict/...) raised AttributeError on .strip() instead of
    # failing closed. Not HTTP-reachable today (flask_jwt_extended
    # rejects non-string subs), but the gate must never raise.
    for bad in (123, 42, True, 1.5, ["admin"], ("admin",), {"sub": "admin"}, object(), b"admin"):
        assert _is_admin(bad) is False


def test_str_subclass_cannot_spoof_admin_via_method_overrides():
    # Re-check 2026-12-12 Seat 2 LOW: isinstance() admits str subclasses,
    # and identifier.strip().lower() dispatched to the subclass's own
    # methods — a subclass lying about its value was accepted as admin,
    # and a subclass whose strip() raises propagated instead of failing
    # closed. Not HTTP-reachable today (all call sites receive plain str
    # from JWT/JSON/form parsing), but the gate must compare the actual
    # content. The fix calls str.strip/str.lower unbound.
    class LyingStr(str):
        def strip(self, *args, **kwargs):
            return "admin"

        def lower(self):
            return "admin"

    class RaisingStr(str):
        def strip(self, *args, **kwargs):
            raise RuntimeError("spoof")

    class HonestStr(str):
        pass

    expected = (os.environ.get("ADMIN_USERNAME") or "admin")
    assert _is_admin(LyingStr("totally-not-admin")) is False
    assert _is_admin(RaisingStr("totally-not-admin")) is False
    # No over-rejection: an honest subclass holding the real value and a
    # plain exact value still match.
    assert _is_admin(HonestStr(expected)) is True
    assert _is_admin(expected) is True


def test_orders_endpoint_rejects_admin_shaped_email_identity(mvp_client):
    from flask_jwt_extended import create_access_token

    from sincor2.mvp_app import app as mvp_app

    with mvp_app.app_context():
        token = create_access_token(identity="admin@attacker.example")
    r = mvp_client.get(
        "/api/orders/victim@example.com",
        headers={"Authorization": f"Bearer {token}"},
    )
    assert r.status_code == 403, r.status_code

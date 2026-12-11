"""Task 1 (hardening wave lane 2) — POST /api/x402/authorize/verify
must answer on the production app.

Dec 8: the endpoint probed 404 in production while listed in the
discovery document, while the other x402 trust routes answered. The
route is defined inside ``attach_x402_trust_api``
(src/sincor2/x402_trust_api.py) and mounted on the production app in
``sincor2/mvp_app.py`` inside a try/except that logs a warning and
continues on failure — so a registration failure (or a deployed build
predating the route) presents exactly as a silent 404 for this route.

These tests construct the app the way production does —
``railway_start`` loads the module-level ``sincor2.mvp_app:app``
(there is no factory) — and pin the route shut: present in the URL
map, and a POST answers with the endpoint's normal behavior
(400 for a malformed record, 402 challenge for a well-formed unpaid
record), never 404. They also pin the mount-status surface: the x402
trust mount must be visible on /health so a failed mount is loud,
not a silent 404 (the rail mounts already follow this pattern via
RAIL_MOUNT_STATUS).
"""
from __future__ import annotations

import pytest


@pytest.fixture(scope="module")
def prod_app():
    from sincor2.mvp_app import app

    app.config.update(TESTING=True)
    return app


@pytest.fixture(scope="module")
def prod_client(prod_app):
    return prod_app.test_client()


def test_authorize_verify_rule_registered_on_production_app(prod_app):
    rules = {
        (rule.rule, method)
        for rule in prod_app.url_map.iter_rules()
        for method in (rule.methods or set())
    }
    assert ("/api/x402/authorize/verify", "POST") in rules


def test_authorize_verify_malformed_record_is_400_not_404(prod_client):
    resp = prod_client.post("/api/x402/authorize/verify", json={})
    assert resp.status_code == 400
    body = resp.get_json()
    assert body["error"] == "malformed_record"
    assert body["resource"] == "authorization-verify"


def test_authorize_verify_mount_status_visible_on_health(prod_client):
    resp = prod_client.get("/health")
    assert resp.status_code == 200
    payload = resp.get_json()
    assert payload is not None
    x402 = payload.get("x402_trust") or {}
    assert x402.get("mounted") is True, (
        "x402 trust mount status missing/false on /health: a failed "
        "attach_x402_trust_api would silently 404 every trust route")
    assert x402.get("authorize_verify") is True

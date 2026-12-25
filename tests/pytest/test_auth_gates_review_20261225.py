"""Regression tests — 2026-12-25 external review, findings 1 and 5.

Finding 5: GET /api/ops/schedulers, /api/outreach/status and
/api/polyclaw/status answered anonymous callers with 200, exposing
scheduler state, outreach configuration, Polyclaw live/dry-run posture
and the trading address. All three are operator surfaces and must sit
behind the same admin gate as every other operator API on this app
(``_require_admin`` in mvp_app: admin session / admin token / admin
key), refusing anonymous and non-admin callers with
``401 {"error": "Unauthorized"}``.

Finding 1: POST /api/signup set ``session['user_email']`` after only a
format check, minting a customer session for an unverified address —
enough to open /dashboard, /obs/vitals and /api/obs/vitals — and sent a
welcome email with no rate limit (lead/email spam vector). Signup is
lead capture only: it still records the lead, but a customer session is
established solely by the real login/verification paths, and the
endpoint is rate-limited per client IP.
"""
from __future__ import annotations

import os
import uuid

import pytest

OPS_PATHS = [
    "/api/ops/schedulers",
    "/api/outreach/status",
    "/api/polyclaw/status",
]


def _admin_pw() -> str:
    return os.environ.get("ADMIN_PASSWORD", "")


@pytest.fixture
def client():
    os.environ.setdefault("FLASK_ENV", "test")
    os.environ.setdefault("ENVIRONMENT", "test")
    from sincor2.mvp_app import app as mvp_app

    mvp_app.config["TESTING"] = True
    return mvp_app.test_client()


def _unique_email(tag: str) -> str:
    return f"review-{tag}-{uuid.uuid4().hex[:12]}@example.invalid"


class TestOpsEndpointsAdminGate:
    @pytest.mark.parametrize("path", OPS_PATHS)
    def test_anonymous_is_refused(self, client, path):
        resp = client.get(path)
        assert resp.status_code == 401, f"{path}: got {resp.status_code}"
        assert resp.get_json() == {"error": "Unauthorized"}

    @pytest.mark.parametrize("path", OPS_PATHS)
    def test_customer_session_is_refused(self, client, path):
        """A plain customer session is not an operator credential."""
        with client.session_transaction() as sess:
            sess["user_email"] = "customer@example.invalid"
            sess["user_name"] = "Customer"
        resp = client.get(path)
        assert resp.status_code == 401, f"{path}: got {resp.status_code}"

    @pytest.mark.parametrize("path", OPS_PATHS)
    def test_wrong_admin_key_is_refused(self, client, path):
        resp = client.get(path, headers={"X-Admin-Key": "not-the-admin-key"})
        assert resp.status_code == 401, f"{path}: got {resp.status_code}"

    @pytest.mark.parametrize("path", OPS_PATHS)
    def test_admin_key_succeeds(self, client, path):
        resp = client.get(path, headers={"X-Admin-Key": _admin_pw()})
        assert resp.status_code == 200, f"{path}: got {resp.status_code}"
        assert resp.get_json() is not None

    def test_polyclaw_admin_payload_keeps_status_fields(self, client):
        resp = client.get(
            "/api/polyclaw/status", headers={"X-Admin-Key": _admin_pw()}
        )
        assert resp.status_code == 200
        body = resp.get_json()
        assert "live_mode" in body and "trading_address" in body


class TestSignupDoesNotMintSession:
    def test_signup_records_lead_but_grants_no_session(self, client):
        email = _unique_email("lead")
        resp = client.post(
            "/api/signup",
            json={"email": email, "name": "Review Probe", "plan": "pilot"},
            environ_base={"REMOTE_ADDR": "198.51.100.23"},
        )
        assert resp.status_code == 200
        assert resp.get_json()["success"] is True

        # Lead capture still happened.
        from sincor2.mvp_app import app as mvp_app, get_db

        with mvp_app.app_context():
            row = get_db().execute(
                "SELECT email FROM customer_profiles WHERE email=?", (email,)
            ).fetchone()
        assert row is not None, "signup no longer records the lead"

        # ...but no customer session was minted.
        with client.session_transaction() as sess:
            assert "user_email" not in sess
            assert "user_name" not in sess

        # The surfaces the unverified session used to unlock stay shut.
        dash = client.get("/dashboard")
        assert dash.status_code == 302
        assert "/login" in dash.headers["Location"]
        assert client.get("/api/obs/vitals").status_code == 401
        page = client.get("/obs/vitals")
        assert page.status_code == 302
        assert "/login" in page.headers["Location"]

    def test_signup_rate_limit_returns_429(self, client):
        ip = "198.51.100.77"
        statuses = []
        for i in range(6):
            resp = client.post(
                "/api/signup",
                json={"email": _unique_email(f"rl{i}"), "name": "Rate Probe"},
                environ_base={"REMOTE_ADDR": ip},
            )
            statuses.append(resp.status_code)
        assert statuses[:5] == [200] * 5, statuses
        assert statuses[5] == 429, statuses

    def test_rate_limited_signup_records_no_lead(self, client):
        ip = "198.51.100.78"
        for i in range(5):
            resp = client.post(
                "/api/signup",
                json={"email": _unique_email(f"cap{i}"), "name": "Cap Probe"},
                environ_base={"REMOTE_ADDR": ip},
            )
            assert resp.status_code == 200
        blocked_email = _unique_email("blocked")
        resp = client.post(
            "/api/signup",
            json={"email": blocked_email, "name": "Blocked Probe"},
            environ_base={"REMOTE_ADDR": ip},
        )
        assert resp.status_code == 429

        from sincor2.mvp_app import app as mvp_app, get_db

        with mvp_app.app_context():
            row = get_db().execute(
                "SELECT email FROM customer_profiles WHERE email=?", (blocked_email,)
            ).fetchone()
        assert row is None, "rate-limited signup must not record a lead"

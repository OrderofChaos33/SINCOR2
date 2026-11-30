"""Base44 fixes #4 and #7.

Fix #4: AMOUNT_TOLERANCE_BPS 150 -> 0. The 1.5% underpayment slack was
pure leakage: the quote is frozen into amount_atomic at checkout
creation and expires in an hour, so drift is handled by expiry.

Fix #7: auth_system.authenticate_user compares the shared admin
credential with hmac.compare_digest (constant time), matching
admin_api_key.py — the production placeholder-password refusal is
unchanged.
"""

import inspect

import sincor2.auth_system as auth_system
import sincor2.platform_payments as pp
from sincor2.auth_system import SINCORAuth


def test_amount_tolerance_is_zero():
    assert pp.AMOUNT_TOLERANCE_BPS == 0


def test_min_amount_formula_is_exact():
    expected = 1_000_003  # odd value: any bps slack would shave units off
    min_amount = expected * (10000 - pp.AMOUNT_TOLERANCE_BPS) // 10000
    assert min_amount == expected


def test_authenticate_uses_compare_digest():
    src = inspect.getsource(auth_system.SINCORAuth.authenticate_user)
    assert "hmac.compare_digest" in src
    assert "username == valid_username" not in src
    assert "password == valid_password" not in src


def test_authenticate_user_accepts_and_rejects(monkeypatch):
    from flask import Flask
    from flask_jwt_extended import JWTManager

    monkeypatch.setenv("FLASK_ENV", "test")
    monkeypatch.setenv("ADMIN_USERNAME", "admin")
    monkeypatch.setenv("ADMIN_PASSWORD", "correct-horse-battery-staple")
    flask_app = Flask(__name__)
    flask_app.config["JWT_SECRET_KEY"] = "test-jwt-secret-key-32-char-minimum-ok"
    JWTManager(flask_app)
    with flask_app.app_context():
        auth = SINCORAuth()
        ok = auth.authenticate_user("admin", "correct-horse-battery-staple")
        assert ok["success"] is True
        bad_pw = auth.authenticate_user("admin", "wrong-password")
        assert bad_pw["success"] is False
        bad_user = auth.authenticate_user("root", "correct-horse-battery-staple")
        assert bad_user["success"] is False


def test_production_placeholder_password_still_refused(monkeypatch):
    monkeypatch.setenv("FLASK_ENV", "production")
    monkeypatch.setenv("ADMIN_USERNAME", "admin")
    monkeypatch.setenv("ADMIN_PASSWORD", "changeme123")
    auth = SINCORAuth()
    res = auth.authenticate_user("admin", "changeme123")
    assert res["success"] is False
    assert res["error_code"] == "admin_password_misconfigured"

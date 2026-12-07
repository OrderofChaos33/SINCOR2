"""Operator panel auth gates.

Behavioral tests:
- /admin-dashboard and /consciousness-transfer on the real sincor2.app
  application (via the shared conftest ``client`` fixture, which builds
  ``sincor2.app.create_app()``) must return 401 unauthenticated.
- /operator on the real ``sincor2.blueprints.pages.pages_bp`` blueprint,
  registered on a fresh Flask app, must 302-redirect unauthenticated
  visitors to /login?next=/operator.
- The CodeQL workflow must parse as YAML and its analyze job must carry
  no ``if`` key (the former ``if: false`` billing-lock skip is removed).
"""
from __future__ import annotations

from pathlib import Path

import pytest
from flask import Flask

REPO_ROOT = Path(__file__).resolve().parents[2]
TEMPLATES = REPO_ROOT / "templates"


# ---------------------------------------------------------------------------
# sincor2.app routes (real app via conftest `client` fixture)
# ---------------------------------------------------------------------------

def test_admin_dashboard_unauthenticated_401(client):
    r = client.get("/admin-dashboard", follow_redirects=False)
    assert r.status_code == 401, r.status_code


def test_consciousness_transfer_unauthenticated_401(client):
    r = client.get("/consciousness-transfer", follow_redirects=False)
    assert r.status_code == 401, r.status_code


# ---------------------------------------------------------------------------
# pages blueprint /operator (real blueprint, behavioral)
# ---------------------------------------------------------------------------

@pytest.fixture()
def pages_client():
    from sincor2.blueprints.pages import pages_bp

    app = Flask(__name__, template_folder=str(TEMPLATES))
    app.register_blueprint(pages_bp)
    app.config["TESTING"] = True
    return app.test_client()


def test_operator_unauthenticated_redirects_to_login(pages_client):
    r = pages_client.get("/operator", follow_redirects=False)
    assert r.status_code == 302, r.status_code
    loc = r.headers.get("Location", "")
    assert loc == "/login?next=/operator" or loc.endswith("/login?next=/operator"), loc


# ---------------------------------------------------------------------------
# CodeQL workflow
# ---------------------------------------------------------------------------

def test_codeql_workflow_enabled():
    import yaml

    data = yaml.safe_load((REPO_ROOT / ".github" / "workflows" / "codeql.yml").read_text())
    assert isinstance(data, dict)
    analyze = data["jobs"]["analyze"]
    assert "if" not in analyze, analyze

"""Human-readable cards contract (founder-directed, 2026-12-09).

Court flagged on the live site that the homepage buttons ("Query live
TOA ->", "Query live quote ->", "Open raw card ->") land humans on raw
JSON. The fix is content negotiation on the two machine endpoints:

- ``GET /.well-known/agent-card.json``
- ``GET /api/a2a/quote``

A request whose Accept header *prefers* text/html (a browser navigation)
gets a human-readable HTML rendering of the same data at the same URL.
Every other request — ``Accept: application/json``, ``*/*``, no Accept
header, or JSON preferred by q-value — gets the exact JSON response the
endpoint has always served (byte-identical body; for quotes, identical
modulo the per-call ``quote_id`` / ``quote_expires_at`` binding fields).

Scope guards pinned here too: negotiation is GET-only (POST /api/a2a/quote
stays JSON for every Accept), and the neighbouring machine surfaces that
were NOT part of the founder's directive — the legacy
``/.well-known/agent.json`` and ``/docs/a2a`` — keep serving JSON for
every Accept header (see test_machine_surfaces.py).
"""
from __future__ import annotations

import json
import os

import pytest

BROWSER = {"Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8"}
JSON_ACCEPT = {"Accept": "application/json"}
STAR = {"Accept": "*/*"}
JSON_PREFERRED = {"Accept": "text/html;q=0.5, application/json;q=1.0"}
HTML_PREFERRED = {"Accept": "application/json;q=0.5, text/html;q=1.0"}

CARD_URL = "/.well-known/agent-card.json"
QUOTE_URL = "/api/a2a/quote?skill_id=toa-decision"


@pytest.fixture
def mvp_client():
    os.environ.setdefault("FLASK_ENV", "test")
    os.environ.setdefault("ENVIRONMENT", "test")
    from sincor2.mvp_app import app as mvp_app

    mvp_app.config["TESTING"] = True
    mvp_app.config["SERVER_NAME"] = None
    return mvp_app.test_client()


def _masked_quote_body(resp) -> str:
    """Quote JSON with the per-call binding fields removed.

    Every paid quote issues a fresh quote_id / expiry by design, so
    byte-identity for the quote surface is judged on everything else.
    """
    payload = json.loads(resp.get_data(as_text=True))
    payload.pop("quote_id", None)
    payload.pop("quote_expires_at", None)
    return json.dumps(payload, sort_keys=True)


# ── Predicate unit tests ────────────────────────────────────────────────────

def test_prefers_html_predicate():
    from sincor2.a2a_human_views import prefers_html

    # prefers_html reads request.accept_mimetypes, so exercise it through
    # a real Flask request context.
    from flask import Flask

    app = Flask(__name__)
    cases = [
        ("text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8", True),
        ("text/html", True),
        ("application/json", False),
        ("*/*", False),
        (None, False),
        ("text/html;q=0.5, application/json;q=1.0", False),
        ("application/json;q=0.5, text/html;q=1.0", True),
        ("text/html;q=0", False),
    ]
    for accept, expected in cases:
        headers = {} if accept is None else {"Accept": accept}
        with app.test_request_context("/", headers=headers):
            from flask import request

            assert prefers_html(request) is expected, accept


# ── Renderer unit tests: escaping ───────────────────────────────────────────

def test_card_renderer_escapes_html():
    from sincor2.a2a_human_views import render_agent_card_html

    card = {
        "name": "<script>alert(1)</script>",
        "description": "Desc <b>bold</b>",
        "version": "1.0",
        "url": "https://getsincor.com/api/a2a",
        "skills": [
            {"id": "x", "name": "<img src=x>", "description": "d",
             "axmPriceDisplay": "1.0000 AXM", "tags": ["t"]},
        ],
    }
    html = render_agent_card_html(card)
    assert "<script>alert(1)</script>" not in html
    assert "&lt;script&gt;" in html
    assert "<img src=x>" not in html
    assert html.startswith("<!DOCTYPE html>")


def test_quote_renderer_escapes_html():
    from sincor2.a2a_human_views import render_quote_html

    payload = {
        "skill_id": "toa-decision",
        "skill_name": "<script>alert(2)</script>",
        "axm_price_display": "1.5000 AXM",
        "note": "note <i>x</i>",
    }
    html = render_quote_html(payload)
    assert "<script>alert(2)</script>" not in html
    assert "&lt;script&gt;" in html
    assert html.startswith("<!DOCTYPE html>")


# ── Agent card: negotiation ─────────────────────────────────────────────────

def test_agent_card_browser_accept_gets_html(mvp_client):
    payload = mvp_client.get(CARD_URL, headers=JSON_ACCEPT).get_json()
    resp = mvp_client.get(CARD_URL, headers=BROWSER)
    assert resp.status_code == 200
    assert "text/html" in resp.headers["Content-Type"]
    assert "Accept" in (resp.headers.get("Vary") or "")
    html = resp.get_data(as_text=True)
    assert html.startswith("<!DOCTYPE html>")
    # Same data, human layout: platform name, description, skill names
    # (compared in escaped form — skill names contain "&").
    from html import escape as _esc

    assert payload["name"] in html
    assert _esc(payload["skills"][0]["name"]) in html
    assert str(len(payload["skills"])) in html
    # A way back to the machine surface is on the page (the Raw JSON
    # control fetches this same URL with Accept: application/json).
    assert "/.well-known/agent-card.json" in html
    assert "application/json" in html
    # Not a raw JSON dump.
    assert '"protocolVersion"' not in html
    assert '"supportedInterfaces"' not in html


@pytest.mark.parametrize("headers", [JSON_ACCEPT, STAR, {}],
                         ids=["json-accept", "star-accept", "no-accept"])
def test_agent_card_machine_accepts_get_identical_json(mvp_client, headers):
    resp = mvp_client.get(CARD_URL, headers=headers)
    assert resp.status_code == 200
    assert resp.headers["Content-Type"].startswith("application/json")
    assert "Accept" in (resp.headers.get("Vary") or "")


def test_agent_card_json_byte_identical_across_machine_accepts(mvp_client):
    bodies = {
        mvp_client.get(CARD_URL, headers=h).get_data()
        for h in (JSON_ACCEPT, STAR, {})
    }
    assert len(bodies) == 1


def test_agent_card_json_preferred_by_qvalue_stays_json(mvp_client):
    resp = mvp_client.get(CARD_URL, headers=JSON_PREFERRED)
    assert resp.status_code == 200
    assert resp.headers["Content-Type"].startswith("application/json")


def test_agent_card_html_preferred_by_qvalue_gets_html(mvp_client):
    resp = mvp_client.get(CARD_URL, headers=HTML_PREFERRED)
    assert resp.status_code == 200
    assert "text/html" in resp.headers["Content-Type"]


# ── Quote: negotiation ──────────────────────────────────────────────────────

def test_quote_browser_accept_gets_html(mvp_client):
    payload = mvp_client.get(QUOTE_URL, headers=JSON_ACCEPT).get_json()
    resp = mvp_client.get(QUOTE_URL, headers=BROWSER)
    assert resp.status_code == 200
    assert "text/html" in resp.headers["Content-Type"]
    assert "Accept" in (resp.headers.get("Vary") or "")
    html = resp.get_data(as_text=True)
    assert html.startswith("<!DOCTYPE html>")
    # Same data, human layout: skill name, display price, the note
    # (compared in escaped form — the skill name contains "&").
    from html import escape as _esc

    assert _esc(payload["skill_name"]) in html
    assert payload["axm_price_display"] in html
    assert payload["note"] in html
    # A way back to the machine surface is on the page (the Raw JSON
    # control fetches this same URL with Accept: application/json).
    assert "/api/a2a/quote?skill_id=toa-decision" in html
    assert "application/json" in html
    # Not a raw JSON dump.
    assert '"axm_price_wei"' not in html
    assert '"quote_id"' not in html


def test_quote_browser_accept_other_skill_gets_html(mvp_client):
    url = "/api/a2a/quote?skill_id=lead-enrichment"
    from html import escape as _esc

    payload = mvp_client.get(url, headers=JSON_ACCEPT).get_json()
    resp = mvp_client.get(url, headers=BROWSER)
    assert resp.status_code == 200
    assert "text/html" in resp.headers["Content-Type"]
    assert _esc(payload["skill_name"]) in resp.get_data(as_text=True)


@pytest.mark.parametrize("headers", [JSON_ACCEPT, STAR, {}],
                         ids=["json-accept", "star-accept", "no-accept"])
def test_quote_machine_accepts_get_json(mvp_client, headers):
    resp = mvp_client.get(QUOTE_URL, headers=headers)
    assert resp.status_code == 200
    assert resp.headers["Content-Type"].startswith("application/json")
    assert "Accept" in (resp.headers.get("Vary") or "")
    assert resp.get_json()["skill_id"] == "toa-decision"


def test_quote_json_identical_across_machine_accepts(mvp_client):
    masked = {
        _masked_quote_body(mvp_client.get(QUOTE_URL, headers=h))
        for h in (JSON_ACCEPT, STAR, {})
    }
    assert len(masked) == 1


def test_quote_json_preferred_by_qvalue_stays_json(mvp_client):
    resp = mvp_client.get(QUOTE_URL, headers=JSON_PREFERRED)
    assert resp.status_code == 200
    assert resp.headers["Content-Type"].startswith("application/json")


def test_quote_post_never_negotiates(mvp_client):
    resp = mvp_client.post(
        "/api/a2a/quote", json={"skill_id": "toa-decision"}, headers=BROWSER)
    assert resp.status_code == 200
    assert resp.headers["Content-Type"].startswith("application/json")
    assert resp.get_json()["skill_id"] == "toa-decision"


# ── Scope guards: neighbours keep JSON for every Accept ─────────────────────

def test_legacy_card_still_json_for_browser_accept(mvp_client):
    resp = mvp_client.get("/.well-known/agent.json", headers=BROWSER)
    assert resp.status_code == 200
    assert resp.headers["Content-Type"].startswith("application/json")


def test_docs_a2a_still_json_for_browser_accept(mvp_client):
    resp = mvp_client.get("/docs/a2a", headers=BROWSER)
    assert resp.status_code == 200
    assert resp.headers["Content-Type"].startswith("application/json")

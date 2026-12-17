"""Zero-call Pilot checkout + Scope & Triage gate (founder, 2026-12-17).

The Pilot sells without a call: the Pilot page carries no scope-call
language, defines one bounded system in plain numbers, and its primary
CTA is "Start with the Pilot" on the existing PayPal checkout. The
/triage form takes Court's four hard data points, stores each
submission as a lead with its computed triage class, and answers with
the routing message for that class. Only QUALIFIED is offered a live
scope call; that offer is Court's explicit design.
"""
from __future__ import annotations

import json
from datetime import date, timedelta

import pytest

from sincor2 import revenue_pipeline as rp


@pytest.fixture()
def client(tmp_path, monkeypatch):
    monkeypatch.setenv("SINCOR_DATA_DIR", str(tmp_path / "rp"))
    monkeypatch.delenv("RESEND_API_KEY", raising=False)
    monkeypatch.delenv("SINCOR_REVENUE_PIPELINE", raising=False)
    rp.reset_rate_limiter()
    from sincor2.mvp_app import app

    app.config.update(TESTING=True)
    return app.test_client()


def _in(days: int) -> str:
    return (date.today() + timedelta(days=days)).isoformat()


def _submit(client, **over):
    data = {
        "name": "Jamie Rivera",
        "email": "jamie@fundprotocol.io",
        "repo": "https://github.com/fundprotocol/core",
        "launch_date": _in(10),
        "budget": "9500+",
        "decision_maker": "yes",
        "notes": "One lending vault on Base.",
    }
    data.update(over)
    return client.post("/triage", data=data)


def _stored(email="jamie@fundprotocol.io"):
    rows = [le for le in rp.list_leads(50) if le["email"] == email]
    return rows[0] if rows else None


def _stored_class(email="jamie@fundprotocol.io"):
    row = _stored(email)
    assert row is not None, "triage submission was not stored as a lead"
    return json.loads(row["meta"])["triage_class"]


# ---------------------------------------------------------------------------
# The form itself
# ---------------------------------------------------------------------------


def test_triage_form_renders_with_the_four_data_points(client):
    resp = client.get("/triage")
    assert resp.status_code == 200
    body = resp.get_data(as_text=True)
    for field in ("name", "email", "repo", "launch_date", "budget", "decision_maker"):
        assert f'name="{field}"' in body
    assert "decision-maker" in body
    assert "mainnet launch date on Base" in body


# ---------------------------------------------------------------------------
# Classification: all three classes, stored with the submission
# ---------------------------------------------------------------------------


def test_triage_qualified_gets_the_scope_call_offer(client):
    resp = _submit(client)
    assert resp.status_code == 200
    body = resp.get_data(as_text=True)
    assert "You qualify for a scope call." in body
    assert "within one business day to schedule" in body
    assert _stored_class() == "QUALIFIED"
    row = _stored()
    assert row["source"] == "triage"
    assert "class: QUALIFIED" in row["detail"]


def test_triage_routed_when_launch_is_far_out(client):
    resp = _submit(client, launch_date=_in(90))
    body = resp.get_data(as_text=True)
    assert "Start with the free scanner." in body
    assert 'href="/scan"' in body
    assert _stored_class() == "ROUTED"


def test_triage_routed_without_budget(client):
    resp = _submit(client, budget="not_approved")
    assert "Start with the free scanner." in resp.get_data(as_text=True)
    assert _stored_class() == "ROUTED"


def test_triage_routed_when_not_decision_maker(client):
    resp = _submit(client, decision_maker="no")
    assert "Start with the free scanner." in resp.get_data(as_text=True)
    assert _stored_class() == "ROUTED"


def test_triage_middle_band_gets_a_written_reply(client):
    resp = _submit(client, launch_date=_in(45), budget="3500+")
    body = resp.get_data(as_text=True)
    assert "We reply in writing." in body
    assert "in writing within one business day" in body
    # The scope-call offer itself is reserved for QUALIFIED. (The page
    # lede describes the gate, so the check is on the offer heading.)
    assert "You qualify for a scope call." not in body
    assert _stored_class() == "MIDDLE"


# ---------------------------------------------------------------------------
# Required fields are enforced, and nothing is stored on a bad submit
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "drop",
    ["name", "email", "repo", "launch_date", "budget", "decision_maker"],
)
def test_triage_missing_required_field_is_rejected(client, drop):
    data = {
        "name": "Jamie Rivera",
        "email": "jamie@fundprotocol.io",
        "repo": "https://github.com/fundprotocol/core",
        "launch_date": _in(10),
        "budget": "9500+",
        "decision_maker": "yes",
    }
    del data[drop]
    resp = client.post("/triage", data=data)
    assert resp.status_code == 400
    assert _stored() is None


def test_triage_bad_values_are_rejected(client):
    assert _submit(client, budget="plenty").status_code == 400
    assert _submit(client, decision_maker="maybe").status_code == 400
    assert _submit(client, launch_date="next spring").status_code == 400
    assert _submit(client, email="not-an-email").status_code == 400
    assert _stored() is None


# ---------------------------------------------------------------------------
# Change 1: the zero-call Pilot pages
# ---------------------------------------------------------------------------


def test_pilot_page_is_zero_call_with_numeric_scope(client):
    body = client.get("/venom/pilot").get_data(as_text=True)
    assert "scope call" not in body
    assert "Scope call" not in body
    assert "Start with the Pilot →" in body
    # The primary CTA rides the existing PayPal checkout link.
    assert "https://www.paypal.com/ncp/payment/KDEQPUQKQH46W" in body
    assert "up to 1,500 lines of Solidity, or 1 core protocol module" in body
    assert "Paying locks your slot" in body
    assert "kickoff is arranged in writing after payment" in body
    assert 'href="/triage"' in body
    # Canon prices, unchanged.
    assert "$3,500" in body and "$9,500" in body


def test_venom_page_is_zero_call_and_links_triage(client):
    body = client.get("/venom").get_data(as_text=True)
    assert "scope call" not in body
    assert "One bounded system: up to 1,500 lines of Solidity, or 1 core protocol module" in body
    assert 'href="/triage"' in body

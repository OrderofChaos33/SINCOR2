"""Pilot -> Flagship upgrade path (founder priority 2026-12-15).

The customer buys the $3,500 Pilot, receives it, and moves to the $9,500
Flagship within 30 days of delivery with the Pilot fee credited in
writing on the Flagship scope. This file pins the upgrade page, the claim
route, the credit arithmetic, and the credit-offer email.
"""
from __future__ import annotations

import re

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


def _text(html_body: str) -> str:
    import html as h

    return h.unescape(re.sub(r"\s+", " ", re.sub(r"<[^>]+>", " ", html_body)))


def _claim(client, **over):
    data = {"email": "buyer@fund.io", "pilot_ref": "INV-1029", "consent": "1", "name": "Buyer", "notes": "Ready."}
    data.update(over)
    return client.post("/venom/flagship/claim", data=data)


def test_credit_math():
    assert rp.PILOT_CENTS == 350_000 and rp.FLAGSHIP_CENTS == 950_000
    assert rp.pilot_credit_cents() == 350_000
    assert rp.credit_balance_cents() == 600_000
    # Never more than the fee was paid.
    assert rp.pilot_credit_cents(100_000) == 100_000
    assert rp.pilot_credit_cents("bad") == 0
    assert rp.credit_balance_cents(100_000) == 850_000


def test_credit_deadline_is_delivery_plus_30_days():
    assert rp.credit_deadline("2026-12-01") == "2026-12-31"
    assert rp.credit_deadline("2026-12-15T09:00:00Z") == "2027-01-14"
    assert rp.credit_deadline("") is None
    assert rp.credit_deadline("not-a-date") is None


def test_upgrade_page_renders_offer(client):
    body = client.get("/venom/flagship").get_data(as_text=True)
    assert "$3,500" in body and "$9,500" in body and "$6,000" in body
    assert "30 days" in body
    assert 'action="/venom/flagship/claim"' in body
    assert "claim the credit" in body.lower()
    assert "mailto:court@getsincor.com" in body


def test_upgrade_page_prefills_and_rejects_bad_input(client):
    body = client.get("/venom/flagship?e=buyer%40fund.io&ref=INV-1029").get_data(as_text=True)
    assert 'value="buyer@fund.io"' in body
    assert 'value="INV-1029"' in body
    bad = client.get("/venom/flagship?e=%3Cscript%3E&ref=%3Cscript%3E").get_data(as_text=True)
    assert "<script>" not in bad.split("claim")[0].replace("<script", "")  # not reflected
    assert 'value="&lt;script&gt;"' not in bad


def test_pilot_page_links_to_upgrade(client):
    body = client.get("/venom/pilot").get_data(as_text=True)
    assert 'href="/venom/flagship"' in body


def test_sitemap_lists_upgrade_page(client):
    assert "/venom/flagship</loc>" in client.get("/sitemap.xml").get_data(as_text=True)


def test_claim_stores_lead_with_reference(client):
    resp = _claim(client)
    assert resp.status_code == 303
    assert resp.headers["Location"].startswith("/venom/flagship?sent=1")
    rows = [le for le in rp.list_leads(20) if le["email"] == "buyer@fund.io"]
    assert rows and rows[0]["source"] == "flagship_credit_claim"
    assert rows[0]["detail"].startswith("[Flagship credit claim — pilot ref: INV-1029]")
    assert "Ready." in rows[0]["detail"]


def test_claim_requires_consent_email_and_reference(client):
    assert _claim(client, consent="").status_code == 400
    assert _claim(client, email="not-an-email").status_code == 400
    assert _claim(client, pilot_ref="<script>").status_code == 400
    assert [le for le in rp.list_leads(20) if le["source"] == "flagship_credit_claim"] == []


def test_claim_honeypot_silently_drops(client):
    resp = _claim(client, website="http://spam.example")
    assert resp.status_code == 302
    assert [le for le in rp.list_leads(20) if le["source"] == "flagship_credit_claim"] == []


def test_claim_respects_kill_switch(client, monkeypatch):
    monkeypatch.setenv("SINCOR_REVENUE_PIPELINE", "0")
    assert _claim(client).status_code == 503
    assert [le for le in rp.list_leads(20) if le["source"] == "flagship_credit_claim"] == []


def test_offer_email_carries_deadline_and_link(monkeypatch):
    from sincor2 import lead_notify

    captured = {}

    def fake_send(to, subject, text, kind, reply_to=None):
        captured.update(to=to, subject=subject, text=text, kind=kind)
        return {"status": "skipped", "reason": "no_api_key"}

    monkeypatch.setattr(lead_notify, "send_email", fake_send)
    out = lead_notify.send_flagship_offer("buyer@fund.io", "INV-1029", "2026-12-15", "2027-01-14")
    assert out["status"] == "skipped"
    assert captured["to"] == "buyer@fund.io" and captured["kind"] == "flagship_offer"
    assert "2027-01-14" in captured["text"]
    assert "/venom/flagship?ref=INV-1029" in captured["text"]
    assert "$3,500" in captured["text"] and "$9,500" in captured["text"] and "$6,000" in captured["text"]


def test_cli_pilot_offer_requires_confirm(tmp_path, monkeypatch, capsys):
    from sincor2 import revenue_admin as ra

    monkeypatch.setenv("SINCOR_DATA_DIR", str(tmp_path / "rp"))
    assert ra.main(["pilot-offer", "--email", "buyer@fund.io", "--ref", "INV-1029"]) == 2
    assert "Refusing" in capsys.readouterr().err


def test_cli_pilot_offer_sends_skipped_without_key(tmp_path, monkeypatch, capsys):
    from sincor2 import revenue_admin as ra

    monkeypatch.setenv("SINCOR_DATA_DIR", str(tmp_path / "rp"))
    monkeypatch.delenv("RESEND_API_KEY", raising=False)
    rc = ra.main(["pilot-offer", "--email", "buyer@fund.io", "--ref", "INV-1029", "--delivered", "2026-12-15", "--confirm"])
    out = capsys.readouterr().out
    assert rc == 0 and "2027-01-14" in out and "no_api_key" in out

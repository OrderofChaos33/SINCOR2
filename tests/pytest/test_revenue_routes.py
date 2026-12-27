"""HTTP tests for the revenue routes.

  /r/<code>        referral click + cookie
  /rewards         program page, join flow, consent required
  /scan/report     optional capture after a free scan (no gate on the scan)
  /contact         inquiry is stored and acknowledged, never dropped
  /api/revenue/*   admin-gated ledger views
"""
from __future__ import annotations

import pytest

from sincor2 import revenue_pipeline as rp


@pytest.fixture()
def client(tmp_path, monkeypatch):
    monkeypatch.setenv("SINCOR_DATA_DIR", str(tmp_path / "rp"))
    monkeypatch.delenv("RESEND_API_KEY", raising=False)
    rp.reset_rate_limiter()
    from sincor2.mvp_app import app

    app.config.update(TESTING=True)
    return app.test_client()


def _ref(email="owner@acme-robotics.io"):
    ref, _ = rp.create_referral(email)
    return ref


def test_referral_link_counts_click_and_sets_cookie(client):
    ref = _ref()
    resp = client.get(f"/r/{ref['code']}")
    assert resp.status_code == 302 and resp.headers["Location"] == "/"
    assert resp.headers["Cache-Control"] == "no-store"
    assert rp.get_referral(ref["code"])["clicks"] == 1
    # Invalid and unknown codes never set a cookie.
    bad = client.get("/r/zz")
    assert bad.status_code == 302 and "sincor_ref" not in bad.headers.get("Set-Cookie", "")


def test_referral_redirect_sets_httponly_cookie(client):
    ref = _ref()
    resp = client.get(f"/r/{ref['code'].lower()}")
    cookie = resp.headers.get("Set-Cookie", "")
    assert "sincor_ref=" + ref["code"] in cookie
    assert "HttpOnly" in cookie and "SameSite=Lax" in cookie


def test_rewards_page_terms_and_leaderboard(client):
    # RETIRED Dec 27, 2026: the store-credit rewards scheme was
    # replaced by the Partner Program; the page is a retirement notice.
    _ref()
    resp = client.get("/rewards")
    assert resp.status_code == 200
    body = resp.get_data(as_text=True)
    assert "retired" in body
    assert "/partners" in body
    assert "Leaderboard" not in body
    assert "store credit" not in body.lower()


def test_rewards_join_requires_consent(client):
    # RETIRED: join answers 410 Gone regardless of the payload and
    # creates nothing.
    resp = client.post("/rewards/join", data={"email": "buyer@acme.io"})
    assert resp.status_code == 410
    assert rp.leaderboard(5) == []


def test_rewards_join_creates_code_and_shows_it(client):
    # RETIRED: no code is created and no lead is recorded.
    resp = client.post(
        "/rewards/join", data={"email": "buyer@acme.io", "consent": "1"}, follow_redirects=True
    )
    assert resp.status_code == 410
    assert rp.referral_by_email("buyer@acme.io") is None
    assert rp.lead_count() == 0


def test_rewards_join_honeypot_is_silent(client):
    # RETIRED: the join endpoint is gone for bots and humans alike.
    resp = client.post("/rewards/join", data={"email": "b@acme.io", "consent": "1", "website": "spam"})
    assert resp.status_code == 410
    assert rp.referral_by_email("b@acme.io") is None


def test_rewards_join_bad_email(client):
    # RETIRED: 410 Gone, no validation surface remains.
    resp = client.post("/rewards/join", data={"email": "nope", "consent": "1"})
    assert resp.status_code == 410


def test_scan_report_requires_consent(client):
    resp = client.post("/scan/report", data={"email": "buyer@acme.io", "rating": "D"})
    assert resp.status_code == 400
    assert rp.lead_count() == 0


def test_scan_report_stores_rating_and_counts_only(client):
    ref = _ref()
    client.get(f"/r/{ref['code']}")
    resp = client.post(
        "/scan/report",
        data={"email": "buyer@acme.io", "consent": "1", "rating": "d",
              "critical": "2", "high": "1", "medium": "0", "low": "7"},
    )
    assert resp.status_code == 303
    lead = rp.list_leads(5)[0]
    assert lead["kind"] == "scan_result" and lead["rating"] == "D"
    assert lead["ref_code"] == ref["code"]
    assert '"CRITICAL":2' in lead["meta"].replace(" ", "")
    assert "files" not in lead["meta"]
    assert rp.get_referral(ref["code"])["signups"] == 1


def test_scan_page_has_no_email_gate(client):
    body = client.get("/scan").get_data(as_text=True)
    assert 'type="email"' not in body


def test_scan_result_offers_optional_capture(client):
    import io

    body = client.post(
        "/scan", data={"files": [(io.BytesIO(b"API_KEY=abcd\n"), "cfg.env")]},
        content_type="multipart/form-data",
    ).get_data(as_text=True)
    assert "/scan/report" in body
    assert 'type="email"' in body


def test_contact_inquiry_is_stored(client):
    resp = client.post(
        "/contact", data={"name": "Dana", "email": "dana@acme.io",
                          "message": "We want the Pilot for our protocol."}
    )
    assert resp.status_code == 302
    leads = rp.list_leads(5)
    assert len(leads) == 1
    assert leads[0]["kind"] == "sales_inquiry" and leads[0]["name"] == "Dana"
    assert "Pilot" in leads[0]["detail"]


def test_contact_rejects_missing_fields(client):
    assert client.post("/contact", data={"email": "d@acme.io"}).status_code == 400


def test_admin_leads_requires_key_and_masks_email(client):
    rp.record_lead("sales_inquiry", "catherine@acme.io")
    assert client.get("/api/revenue/leads").status_code == 403
    resp = client.get("/api/revenue/leads", headers={"X-Admin-Key": "admin-password-32-char-minimum-ok"})
    assert resp.status_code == 200
    data = resp.get_json()
    assert data["chain_intact"] is True
    assert data["leads"][0]["email"] == "ca***@acme.io"
    assert "catherine" not in str(data)


def test_referral_admin_view(client):
    ref = _ref()
    assert client.get(f"/api/revenue/referral/{ref['code']}").status_code == 403
    resp = client.get(
        f"/api/revenue/referral/{ref['code']}", headers={"X-Admin-Key": "admin-password-32-char-minimum-ok"}
    )
    assert resp.status_code == 200 and resp.get_json()["owner_email"] == "ow***@acme-robotics.io"


def test_pipeline_disabled_closes_capture_routes(client, monkeypatch):
    monkeypatch.setenv("SINCOR_REVENUE_PIPELINE", "0")
    assert client.post("/scan/report", data={"email": "b@acme.io", "consent": "1"}).status_code == 503
    # /rewards/join is retired outright (410), pipeline switch or not.
    assert client.post("/rewards/join", data={"email": "b@acme.io", "consent": "1"}).status_code == 410

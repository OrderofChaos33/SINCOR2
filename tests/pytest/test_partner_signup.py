"""Partner-program signup portal tests (/partners + /api/partners/apply).

Court ordered this page Dec 22, 2026: a partner signup portal modeled on
a referral-partner application form, with applications deposited into
Postgres (the ``partner_applications`` table) — never a local file.
The store mirrors sincor2.scheduler_ledger's SQLAlchemy pattern, so the
test harness runs it against SQLite (the existing test-DB backend for
that pattern) while production resolves DATABASE_URL -> Postgres.

Pinned behavior:
  * GET /partners -> 200, program terms (10% share on tagged closes,
    Pilot $3,500 / Flagship $9,500) and the application form.
  * POST valid JSON -> 200 success and exactly one row in the DB,
    readable back with status 'new'.
  * POST missing required fields -> 400, no row.
  * POST invalid email -> 400, no row.
  * POST with the honeypot filled -> success response, no row (spam
    guard: bots learn nothing).
  * POST with no database store available -> 503, never a fake success.
  * No Blockchain IQ name anywhere on the page (their name is never
    used in SINCOR marketing copy).
"""
from __future__ import annotations

import pytest

VALID = {
    "full_name": "Pat Partner",
    "company": "Partner Co",
    "email": "pat@partner.example",
    "website": "https://partner.example",
    "audience": "Runs a builder community of agent developers.",
    "est_monthly_referrals": "4",
    "notes": "Met at a hackathon.",
}


@pytest.fixture(scope="module")
def client():
    from sincor2.mvp_app import app

    app.config.update(TESTING=True)
    return app.test_client()


@pytest.fixture()
def store(tmp_path):
    from sincor2.partner_applications import (
        get_partner_store,
        reset_partner_store,
    )

    url = f"sqlite:///{tmp_path}/partner_applications.db"
    seeded = get_partner_store(url)
    assert seeded is not None
    yield seeded
    reset_partner_store()


def test_partners_page_renders_form_and_terms(client):
    resp = client.get("/partners")
    assert resp.status_code == 200
    body = resp.get_data(as_text=True)
    assert "SINCOR Partner Program" in body
    assert "10% partner share on tagged closes" in body
    assert "$3,500" in body
    assert "$9,500" in body
    assert "3 business days" in body
    # The application form and every field from the spec.
    assert 'action="/api/partners/apply"' in body
    for field in (
        "full_name",
        "company",
        "email",
        "website",
        "audience",
        "est_monthly_referrals",
        "notes",
        "sincor_hp",  # honeypot
    ):
        assert f'name="{field}"' in body, f"form field missing: {field}"
    # Never the Blockchain IQ name, never a payment processor.
    assert "Blockchain IQ" not in body
    assert "blockchainiq" not in body.lower()
    assert "Stripe" not in body
    assert "Plaid" not in body


def test_valid_application_lands_in_db(client, store):
    resp = client.post("/api/partners/apply", json=VALID)
    assert resp.status_code == 200
    body = resp.get_json()
    assert body["success"] is True
    assert "3 business days" in body["message"]

    rows = store.list_applications()
    assert len(rows) == 1
    row = rows[0]
    assert row["full_name"] == "Pat Partner"
    assert row["company"] == "Partner Co"
    assert row["email"] == "pat@partner.example"
    assert row["website"] == "https://partner.example"
    assert row["audience"] == VALID["audience"]
    assert row["est_monthly_referrals"] == 4
    assert row["notes"] == VALID["notes"]
    assert row["status"] == "new"
    assert row["created_at"] is not None


def test_minimal_valid_application(client, store):
    resp = client.post(
        "/api/partners/apply",
        json={"full_name": "Min", "company": "Min Co", "email": "min@co.example"},
    )
    assert resp.status_code == 200
    rows = store.list_applications()
    assert len(rows) == 1
    assert rows[0]["website"] is None
    assert rows[0]["est_monthly_referrals"] is None


def test_form_post_redirects_to_confirmation(client, store):
    resp = client.post("/api/partners/apply", data=VALID)
    assert resp.status_code == 303
    assert "/partners?received=1" in resp.headers["Location"]
    assert store.count() == 1
    page = client.get("/partners?received=1")
    assert page.status_code == 200
    assert "Application received" in page.get_data(as_text=True)


@pytest.mark.parametrize("missing", ["full_name", "company", "email"])
def test_missing_required_field_rejected(client, store, missing):
    payload = {k: v for k, v in VALID.items() if k != missing}
    resp = client.post("/api/partners/apply", json=payload)
    assert resp.status_code == 400
    assert resp.get_json()["success"] is False
    assert missing in resp.get_json()["fields"]
    assert store.count() == 0


@pytest.mark.parametrize(
    "bad_email", ["not-an-email", "pat@", "@partner.example", "pat@partner"]
)
def test_invalid_email_rejected(client, store, bad_email):
    payload = dict(VALID, email=bad_email)
    resp = client.post("/api/partners/apply", json=payload)
    assert resp.status_code == 400
    assert "email" in resp.get_json()["fields"]
    assert store.count() == 0


def test_bad_referral_count_rejected(client, store):
    payload = dict(VALID, est_monthly_referrals="-3")
    resp = client.post("/api/partners/apply", json=payload)
    assert resp.status_code == 400
    assert store.count() == 0


def test_honeypot_submission_dropped_silently(client, store):
    payload = dict(VALID, sincor_hp="http://spam.example")
    resp = client.post("/api/partners/apply", json=payload)
    # Indistinguishable from a real success — but nothing was inserted.
    assert resp.status_code == 200
    assert resp.get_json()["success"] is True
    assert store.count() == 0


def test_no_store_available_is_503_not_fake_success(client):
    from sincor2.partner_applications import reset_partner_store

    reset_partner_store()
    resp = client.post("/api/partners/apply", json=VALID)
    assert resp.status_code == 503
    assert resp.get_json()["success"] is False

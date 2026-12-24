"""Send guard, Resend webhook, /proofs page and CRM 3-touch follow-ups.

Court directive 2026-12-24: 1,000-2,000/day ceiling across warmed
secondary domains, never cold from getsincor.com, no domain burn.
"""
from __future__ import annotations

import base64
import hashlib
import hmac
import json
import time

import pytest


@pytest.fixture()
def guard(tmp_path, monkeypatch):
    monkeypatch.setenv("SINCOR_DATA_DIR", str(tmp_path))
    import importlib

    from sincor2 import comms_compliance, send_guard

    importlib.reload(comms_compliance)
    importlib.reload(send_guard)
    monkeypatch.setattr(comms_compliance, "_db_path", lambda: tmp_path / "comms_compliance.db")
    for k in ("OUTREACH_SENDING_MAILBOXES", "OUTREACH_COLD_FROM_PRIMARY",
              "OUTREACH_DAILY_LIMIT", "OUTREACH_PER_MAILBOX_STEADY",
              "OUTREACH_PER_DOMAIN_DAILY_LIMIT", "OUTREACH_SEND_WINDOW",
              "OUTREACH_WINDOW_DAYS", "OUTREACH_PRIMARY_DOMAIN", "OUTREACH_REPLY_TO"):
        monkeypatch.delenv(k, raising=False)
    return send_guard


def test_cold_blocked_without_secondary_mailboxes(guard, monkeypatch):
    monkeypatch.setattr(guard, "in_send_window", lambda now=None: True)
    ok, reason, box = guard.check("a@prospect.com", purpose="cold", from_email="support@getsincor.com")
    assert not ok and reason == "no_cold_mailbox" and box is None


def test_cold_never_from_primary_even_if_listed(guard, monkeypatch):
    monkeypatch.setenv("OUTREACH_SENDING_MAILBOXES", "support@getsincor.com")
    monkeypatch.setattr(guard, "in_send_window", lambda now=None: True)
    assert guard.choose_mailbox("cold", "support@getsincor.com") is None
    monkeypatch.setenv("OUTREACH_COLD_FROM_PRIMARY", "true")
    assert guard.choose_mailbox("cold", "support@getsincor.com") == "support@getsincor.com"


def test_warm_sends_use_from_email(guard):
    ok, reason, box = guard.check("a@prospect.com", purpose="warm", from_email="court@getsincor.com")
    assert ok and box == "court@getsincor.com"


def test_blocked_recipients_never_send(guard):
    ok, reason, _ = guard.check("jeremy@blockchainiq.co", purpose="warm")
    assert not ok and reason == "blocked_recipient"


def test_warmup_ramp_and_rotation(guard, monkeypatch):
    monkeypatch.setenv("OUTREACH_SENDING_MAILBOXES", "a@one.io,b@two.io")
    monkeypatch.setenv("OUTREACH_PER_MAILBOX_STEADY", "40")
    monkeypatch.setattr(guard, "in_send_window", lambda now=None: True)
    assert guard.warmup_cap("a@one.io") == 10  # day 1
    for i in range(10):
        guard.record_send(f"u{i}@p{i}.com", "a@one.io")
    assert guard.mailbox_remaining("a@one.io") == 0
    assert guard.choose_mailbox("cold") == "b@two.io"  # rotation to the fresh box
    assert guard.choose_mailbox("cold") == "b@two.io"


def test_ramp_grows_with_age(guard, monkeypatch):
    monkeypatch.setenv("OUTREACH_SENDING_MAILBOXES", "a@one.io")
    now = time.time()
    assert guard.warmup_cap("a@one.io", now=now) == 10
    assert guard.warmup_cap("a@one.io", now=now + 3 * 86400) == 40
    assert guard.warmup_cap("a@one.io", now=now + 30 * 86400) == 40  # steady cap


def test_send_window_ct_hours(guard, monkeypatch):
    from datetime import datetime

    monkeypatch.setenv("OUTREACH_SEND_WINDOW", "09-17")
    monkeypatch.setenv("OUTREACH_WINDOW_DAYS", "1-5")
    tz = guard.TZ
    assert guard.in_send_window(datetime(2026, 12, 24, 10, 0, tzinfo=tz))   # Thu 10:00
    assert not guard.in_send_window(datetime(2026, 12, 24, 3, 0, tzinfo=tz))
    assert not guard.in_send_window(datetime(2026, 12, 26, 10, 0, tzinfo=tz))  # Sat


def test_health_pause_on_early_complaint(guard):
    guard.record_send("a@x.com", "s@s.io")
    guard.record_event("complaint", "a@x.com")
    ok, reason = guard.check_health()
    assert not ok and reason.startswith("paused")
    assert guard.check("b@y.com", purpose="warm")[1].startswith("paused")


def test_health_pause_on_bounce_rate(guard):
    for i in range(100):
        guard.record_send(f"u{i}@p.com", "s@s.io")
    for i in range(5):
        guard.record_event("bounce_hard", f"u{i}@p.com")
    ok, reason = guard.check_health()
    assert not ok and reason == "paused_bounce"


def test_hard_bounce_suppresses(guard):
    from sincor2 import comms_compliance

    guard.record_event("bounce_hard", "Gone@Example.com")
    assert comms_compliance.is_suppressed("gone@example.com")


def test_personalization_gate(guard):
    assert "unresolved_placeholder" in guard.personalization_issues("Re: x", "Hi <first name>,")
    assert "em_dash" in guard.personalization_issues("x", "one \u2014 two")
    clean = ("Re: Payment flow review for Acme", "Hi Acme,\n\nFollowing up with the actual evidence.")
    assert guard.personalization_issues(*clean) == []


def test_global_cap_blocks(guard, monkeypatch):
    monkeypatch.setenv("OUTREACH_DAILY_LIMIT", "2")
    from sincor2 import comms_compliance

    comms_compliance.record_send("a@p.com")
    comms_compliance.record_send("b@p.com")
    assert guard.check("c@p.com", purpose="warm")[1] == "global_cap"


def test_recipient_domain_cap(guard):
    from sincor2 import comms_compliance

    for i in range(3):
        comms_compliance.record_send(f"u{i}@bigcorp.com")
    assert guard.check("u9@bigcorp.com", purpose="warm")[1] == "recipient_domain_cap"


def test_svix_signature_roundtrip(guard):
    key = b"secret-key-bytes-1234"
    secret = "whsec_" + base64.b64encode(key).decode()
    body = json.dumps({"type": "email.bounced"}).encode()
    sid, ts = "msg_1", str(int(time.time()))
    sig = base64.b64encode(hmac.new(key, f"{sid}.{ts}.".encode() + body, hashlib.sha256).digest()).decode()
    h = {"svix-id": sid, "svix-timestamp": ts, "svix-signature": f"v1,{sig}"}
    assert guard.verify_svix(h, body, secret)
    assert not guard.verify_svix(h, body + b"x", secret)
    assert not guard.verify_svix(h, body, "")
    old = dict(h, **{"svix-timestamp": str(int(time.time()) - 3600)})
    assert not guard.verify_svix(old, body, secret)


def test_resend_webhook_records_and_fails_closed(guard, monkeypatch):
    from sincor2.blueprints import email_events as ee

    key = b"k2"
    secret = "whsec_" + base64.b64encode(key).decode()
    app = pytest.importorskip("flask").Flask(__name__)
    app.register_blueprint(ee.email_events_bp)
    client = app.test_client()
    body = json.dumps({"type": "email.complained", "data": {"to": ["bad@x.com"]}}).encode()
    # no secret configured -> 503
    monkeypatch.delenv("RESEND_WEBHOOK_SECRET", raising=False)
    assert client.post("/webhooks/resend", data=body).status_code == 503
    monkeypatch.setenv("RESEND_WEBHOOK_SECRET", secret)
    assert client.post("/webhooks/resend", data=body).status_code == 401
    sid, ts = "msg_2", str(int(time.time()))
    sig = base64.b64encode(hmac.new(key, f"{sid}.{ts}.".encode() + body, hashlib.sha256).digest()).decode()
    r = client.post("/webhooks/resend", data=body, headers={
        "svix-id": sid, "svix-timestamp": ts, "svix-signature": f"v1,{sig}"})
    assert r.status_code == 200
    assert guard.health()["complaints"] >= 1


def test_proofs_page_renders(guard):
    flask = pytest.importorskip("flask")
    from sincor2.blueprints import proofs as pr

    app = flask.Flask(__name__)
    app.register_blueprint(pr.proofs_bp)
    r = app.test_client().get("/proofs")
    assert r.status_code == 200
    assert b"not yet written to Base" in r.data


def test_followup_candidates_skip_replies_and_biq(guard, monkeypatch):
    from sincor2.outreach_engine import OutreachEngine

    monkeypatch.setenv("OUTREACH_ENABLED", "false")
    eng = OutreachEngine()
    now = time.time()
    eng._sent_meta = {
        "crm:a@keep.com": {"ts": now - 4 * 86400, "touch": 1, "message_id": "<m1@x>"},
        "crm:b@replied.com": {"ts": now - 4 * 86400, "touch": 1, "message_id": "<m2@x>"},
        "crm:jeremy@blockchainiq.co": {"ts": now - 4 * 86400, "touch": 1, "message_id": "<m3@x>"},
        "crm:c@young.com": {"ts": now - 3600, "touch": 1, "message_id": "<m4@x>"},
    }
    monkeypatch.setattr(eng, "_replied_emails", lambda: {"b@replied.com"})
    monkeypatch.setattr(eng, "_lead_names", lambda emails: {"a@keep.com": ("A", "Acme"),
                                                            "jeremy@blockchainiq.co": ("J", "BIQ")})
    cands = eng._followup_candidates()
    assert [(c[0]["email"], c[1], c[2]) for c in cands] == [("a@keep.com", 2, "<m1@x>")]


def test_followup_copy_is_humanized_and_honest(guard, monkeypatch):
    from sincor2.outreach_engine import OutreachEngine

    monkeypatch.setenv("OUTREACH_ENABLED", "false")
    eng = OutreachEngine()
    for touch in (2, 3):
        p = eng._build_crm_followup({"email": "a@b.com", "org": "Acme"}, touch,
                                    "https://getsincor.com/unsubscribe/tok",
                                    "SINCOR Business Solutions LLC, 715 Park Pl, Clinton, IA 52732",
                                    in_reply_to="<m1@x>")
        assert p["headers"]["In-Reply-To"] == "<m1@x>"
        assert "715 Park Pl" in p["text"] and "Unsubscribe" in p["text"]
        assert guard.personalization_issues(p["subject"], p["text"]) == []
    t3 = eng._build_crm_followup({"email": "a@b.com", "org": "Acme"}, 3, "u", "p")["text"]
    assert "$497" in t3 and "$3,500" in t3 and "STOP" in t3
    assert "40,000" not in t3 and "40k" not in t3

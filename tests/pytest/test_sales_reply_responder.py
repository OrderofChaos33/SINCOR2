"""Reply responder: blocklist, machine mail, humanizer, IMAP states, send path."""
from __future__ import annotations

import email
import imaplib

import pytest

from sincor2 import sales_reply_responder as rr


def test_blocklist_covers_biq_and_jeremy():
    assert rr.is_blocked("jeremy@blockchainiq.io")
    assert rr.is_blocked("someone@mail.blockchainiq.com")
    assert rr.is_blocked("Jeremy@Blockchain-IQ.io")
    assert not rr.is_blocked("ayooladopewilly@gmail.com")


def test_machine_mail_detection():
    assert rr.is_machine("noreply@shop.com", {})
    assert rr.is_machine("mailer-daemon@getsincor.com", {})
    assert rr.is_machine("bob@x.com", {"auto-submitted": "auto-replied"})
    assert rr.is_machine("bob@x.com", {"subject": "Out of Office"})
    assert not rr.is_machine("bob@x.com", {"subject": "Re: VENOM review"})


def test_humanizer_flags_em_dash():
    flags = rr.humanizer_flags("We ship the fix — and the proof.")
    assert flags and "em dash" in flags[0]
    assert rr.humanizer_flags("Happy to walk you through it. Court") == []


def test_no_creds(monkeypatch):
    monkeypatch.delenv("ZOHO_MAIL_USER", raising=False)
    monkeypatch.delenv("ZOHO_APP_PASSWORD", raising=False)
    assert rr.poll_once()["status"] == "no_zoho_creds"


def test_imap_disabled_reported(monkeypatch):
    monkeypatch.setenv("ZOHO_MAIL_USER", "court@getsincor.com")
    monkeypatch.setenv("ZOHO_APP_PASSWORD", "x")
    monkeypatch.setenv("ANTHROPIC_API_KEY", "k")

    def boom(user, pw):
        raise imaplib.IMAP4.error(
            b'[ALERT] You are yet to enable IMAP for your account.')

    monkeypatch.setattr(rr, "_imap_connect", boom)
    out = rr.poll_once()
    assert out["status"] == "no_imap" and "enable IMAP" in out["error"]


def test_regenerate_once_then_send_clean(monkeypatch):
    drafts = iter(["Great stuff — let's talk.",
                   "Thanks Ayoola, glad you're interested in the review. It's $497 for one "
                   "payment flow over 4 hours, with every finding backed by a working proof. "
                   "Want me to send the scope today?\n\nCourt"])
    monkeypatch.setattr(rr, "draft_reply", lambda *a, **k: (next(drafts), "m"))
    text, _ = rr.draft_cleanly("Ayoola", "Re: SINCOR", "Interested")
    assert "—" not in text


def test_double_flag_raises(monkeypatch):
    monkeypatch.setattr(rr, "draft_reply", lambda *a, **k: ("not just a fix — really", "m"))
    with pytest.raises(ValueError):
        rr.draft_cleanly("A", "B", "C")


class FakeIMAP:
    def __init__(self, raw: bytes):
        self.raw = raw
        self.flags = []

    def select(self, box, readonly=False):
        return "OK", [b"1"]

    def uid(self, cmd, *args):
        if cmd == "search":
            return "OK", [b"7"]
        if cmd == "fetch":
            return "OK", [(b"7 (BODY[] {n})".replace(b"{n}", b"x"), self.raw)]
        if cmd == "store":
            self.flags.append(args)
            return "OK", [b"7"]
        return "OK", [b""]

    def logout(self):
        return "BYE", [b""]


def test_end_to_end_reply_threaded(monkeypatch):
    raw = (b"From: Ayoola <ayooladopewilly@gmail.com>\r\n"
           b"Subject: Re: SINCOR skills\r\n"
           b"Message-ID: <abc@mail.gmail.com>\r\n"
           b"References: <parent@getsincor.com>\r\n"
           b"Content-Type: text/plain\r\n\r\nWhat does the $497 review include?\r\n")
    fake = FakeIMAP(raw)
    monkeypatch.setenv("ZOHO_MAIL_USER", "court@getsincor.com")
    monkeypatch.setenv("ZOHO_APP_PASSWORD", "x")
    monkeypatch.setenv("ANTHROPIC_API_KEY", "k")
    monkeypatch.setattr(rr, "_imap_connect", lambda u, p: fake)
    monkeypatch.setattr(rr, "draft_cleanly", lambda *a, **k: ("Happy to share the details. Court", "m"))
    sent = {}
    monkeypatch.setattr(rr, "_smtp_send", lambda *a: sent.update(to=a[2], inr=a[5], refs=a[6]) or "<new@getsincor.com>")
    log = []
    monkeypatch.setattr(rr, "_ensure_log", lambda c: None)
    monkeypatch.setattr(rr, "_seen", lambda c, m: False)
    monkeypatch.setattr(rr, "_record", lambda c, *a: log.append(a))
    monkeypatch.setattr(rr, "_mark_lead_replied", lambda c, e: None)

    class FakeConn:
        def close(self): pass

    import psycopg2
    monkeypatch.setattr(psycopg2, "connect", lambda *a, **k: FakeConn())
    from sincor2 import sales_training_data as std
    monkeypatch.setattr(std, "capture_example", lambda **k: 1)

    out = rr.poll_once()
    assert out["replied"] == 1 and out["seen"] == 1
    assert sent["to"] == "ayooladopewilly@gmail.com"
    assert sent["inr"] == "<abc@mail.gmail.com>" and "parent@getsincor.com" in sent["refs"]
    assert fake.flags  # inbound marked seen


def test_end_to_end_biq_blocked(monkeypatch):
    raw = (b"From: Jeremy <jeremy@blockchainiq.io>\r\nSubject: Hi\r\n"
           b"Message-ID: <j@biq>\r\nContent-Type: text/plain\r\n\r\nhello\r\n")
    fake = FakeIMAP(raw)
    monkeypatch.setenv("ZOHO_MAIL_USER", "court@getsincor.com")
    monkeypatch.setenv("ZOHO_APP_PASSWORD", "x")
    monkeypatch.setenv("ANTHROPIC_API_KEY", "k")
    monkeypatch.setattr(rr, "_imap_connect", lambda u, p: fake)
    sent = []
    monkeypatch.setattr(rr, "_smtp_send", lambda *a: sent.append(a))
    monkeypatch.setattr(rr, "_ensure_log", lambda c: None)
    monkeypatch.setattr(rr, "_seen", lambda c, m: False)
    monkeypatch.setattr(rr, "_record", lambda c, *a: None)
    monkeypatch.setattr(rr, "_mark_lead_replied", lambda c, e: None)

    class FakeConn:
        def close(self): pass

    import psycopg2
    monkeypatch.setattr(psycopg2, "connect", lambda *a, **k: FakeConn())
    from sincor2 import sales_training_data as std
    monkeypatch.setattr(std, "capture_example", lambda **k: 1)

    out = rr.poll_once()
    assert out["blocked"] == 1 and out["replied"] == 0 and sent == []

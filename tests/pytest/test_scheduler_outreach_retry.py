"""Aborted outreach runs must not consume the hourly idempotency slot."""
from sincor2 import scheduler


def test_aborted_cycle_leaves_key_open(monkeypatch):
    from sincor2 import scheduler_idempotency as idem

    calls = {"done": 0}
    monkeypatch.setattr(idem, "already_done", lambda key: False)
    monkeypatch.setattr(idem, "mark_done", lambda key: calls.__setitem__("done", calls["done"] + 1))
    monkeypatch.setattr(idem, "record_intent", lambda *a, **k: {})
    guarded = scheduler._effect_guard(
        "outreach_cycle", lambda: {"status": "no_postal_address", "sent": 0})
    guarded()
    assert calls["done"] == 0


def test_real_cycle_marks_key(monkeypatch):
    from sincor2 import scheduler_idempotency as idem

    calls = {"done": 0}
    monkeypatch.setattr(idem, "already_done", lambda key: False)
    monkeypatch.setattr(idem, "mark_done", lambda key: calls.__setitem__("done", calls["done"] + 1))
    monkeypatch.setattr(idem, "record_intent", lambda *a, **k: {})
    guarded = scheduler._effect_guard(
        "outreach_cycle", lambda: {"status": "ok", "sent": 3})
    guarded()
    assert calls["done"] == 1


def test_postal_address_default_and_override(monkeypatch):
    from sincor2 import comms_compliance as cc

    monkeypatch.delenv("SINCOR_POSTAL_ADDRESS", raising=False)
    assert "715 Park Pl" in cc.postal_address() and "Clinton, IA 52732" in cc.postal_address()
    monkeypatch.setenv("SINCOR_POSTAL_ADDRESS", "none")
    assert cc.postal_address() == ""
    monkeypatch.setenv("SINCOR_POSTAL_ADDRESS", "1 Main St")
    assert cc.postal_address() == "1 Main St"


def test_lead_footer_carries_address(monkeypatch):
    from sincor2 import lead_notify

    monkeypatch.delenv("SINCOR_POSTAL_ADDRESS", raising=False)
    text, html = lead_notify._footer("")
    assert "715 Park Pl" in text and "715 Park Pl" in html

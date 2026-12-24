"""Sales memory tiers (LOGBOOK, LESSONS) and subject-line variants."""
from __future__ import annotations

import pytest


@pytest.fixture()
def sl(tmp_path, monkeypatch):
    monkeypatch.setenv("SINCOR_DATA_DIR", str(tmp_path))
    import importlib

    from sincor2 import sales_lessons

    importlib.reload(sales_lessons)
    return sales_lessons


def test_variant_is_stable_and_spreads(sl):
    v = sl.variant_for("a@x.com")
    assert v in ("A", "B", "C")
    assert sl.variant_for("A@X.com ") == v
    seen = {sl.variant_for(f"user{i}@mail.com") for i in range(60)}
    assert seen == {"A", "B", "C"}


def test_subjects_are_distinct_per_variant(sl):
    subs = {sl.subject_for(v, "Acme") for v in ("A", "B", "C")}
    assert len(subs) == 3
    assert all("Acme" in s for s in subs)
    assert sl.subject_for("A", "") == "Payment flow review for your team"


def test_lead_logbook_timeline(sl):
    sl.log_event("Lead@X.com", "sent", "v=A t1 support@getsincor.com")
    sl.log_event("lead@x.com", "replied", "interested: send the link")
    tl = sl.timeline("lead@x.com")
    assert [t["kind"] for t in tl] == ["replied", "sent"]


def test_lessons_weight_on_repeat(sl):
    sl.record_lesson("Close 'not now' in one line.")
    sl.record_lesson("Close 'not now' in one line.")
    sl.record_lesson("Lead with the hook detail.", weight=1)
    got = sl.lessons_for("outreach", limit=5)
    assert got[0] == "Close 'not now' in one line."


def test_reply_outcome_lesson_positive_and_negative(sl):
    sl.reply_outcome_lesson("p@x.com", True, "how much is the pilot")
    sl.reply_outcome_lesson("n@x.com", False, "not now thanks")
    lessons = " ".join(sl.lessons_for("outreach", limit=10))
    assert "Touch 1" in lessons and "not now" in lessons.lower()


def test_variant_stats_reply_rate(sl):
    sl.log_event("a@one.com", "sent", "v=A t1 m")
    sl.log_event("b@one.com", "sent", "v=B t1 m")
    sl.log_event("a@one.com", "replied", "yes")
    st = sl.variant_stats()
    assert st["A"] == {"sent": 1, "replied": 1}
    assert st["B"] == {"sent": 1, "replied": 0}
    assert st["C"] == {"sent": 0, "replied": 0}


def test_engine_crm_payload_uses_variant_subject(sl, monkeypatch):
    from sincor2.outreach_engine import OutreachEngine

    monkeypatch.setenv("OUTREACH_ENABLED", "false")
    eng = OutreachEngine()
    email = "builder@example.org"
    p = eng._build_crm_payload({"email": email, "org": "Acme", "hook": "Ships an L2 rollup"},
                               "https://getsincor.com/unsubscribe/tok",
                               "SINCOR Business Solutions LLC, 715 Park Pl, Clinton, IA 52732")
    assert p["subject"] == sl.subject_for(sl.variant_for(email), "Acme")

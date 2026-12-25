"""Court 2026-12-25: first touch opens with a genuine question; replies pass a quality gate."""
import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "..", "src"))

from sincor2.outreach_engine import OutreachEngine  # noqa: E402
from sincor2 import sales_reply_responder as rr  # noqa: E402


def _payload(lead):
    eng = OutreachEngine.__new__(OutreachEngine)
    eng.from_name = "Court"
    eng.from_email = "support@getsincor.com"
    return eng._build_crm_payload(lead, "https://getsincor.com/unsubscribe/x",
                                  "715 Park Pl, Clinton, IA 52732")


def test_first_touch_opens_with_personalized_question():
    p = _payload({"email": "dana@fusebox.io", "name": "Dana Wells", "org": "Fusebox",
                  "hook": "Fusebox settles agent payouts in USDC"})
    body = p["text"]
    lines = [l for l in body.splitlines() if l.strip()]
    assert lines[0] == "Hi Dana,"
    assert "Fusebox settles agent payouts" in lines[1]
    assert lines[1].endswith("?")
    assert "unsubscribe" in body.lower() and "715 Park Pl" in body
    assert len(body.split()) < 110


def test_first_touch_falls_back_to_org_for_freemail_style_names():
    p = _payload({"email": "x@y.io", "name": "jeremydavidson", "org": "Limetry", "hook": ""})
    assert p["text"].startswith("Hi Limetry,")
    assert "?" in p["text"].splitlines()[2]


def test_first_touch_has_no_dashes():
    p = _payload({"email": "a@b.io", "name": "Ann Lee", "org": "PayCo",
                  "hook": "PayCo runs checkout for marketplaces"})
    body = p["text"]
    assert "\u2014" not in body and "\u2013" not in body and " -- " not in body


def test_quality_gate_flags_off_target_draft():
    their = "Can you share the audit scope and the timeline for the pilot? We need pricing."
    draft = ("Great question! Our agents are the future of everything, and you will love "
             "the community. Zephyr quokkas dance nightly under the moon.\n\nCourt")
    flags = rr.reply_quality_flags(draft, their)
    assert any("does not reference" in f for f in flags)


def test_quality_gate_flags_invented_figure():
    their = "What does the pilot cost?"
    draft = ("Hi Sam, the pilot is $3,500 for 14 days and we have served 212 customers.\n\nCourt")
    flags = rr.reply_quality_flags(draft, their)
    assert any("figure not in catalog" in f for f in flags)
    assert not any("3,500" in f for f in flags)


def test_quality_gate_passes_clean_reply():
    their = "Can you share the pilot scope and timeline?"
    draft = ("Hi Sam, happy to. The VENOM Pilot is 14 days on one bounded system, $3,500, "
             "with the scope fixed in writing before we start. Want me to send the scope "
             "for your settlement flow today?\n\nCourt")
    assert rr.reply_quality_flags(draft, their) == []


def test_quality_gate_flags_template_artifacts_and_repeats():
    their = "Following up on my last note about pricing."
    draft = ("Hi {{name}}, pricing is clear. Pricing is clear. Pricing is clear.\n\nCourt")
    flags = rr.reply_quality_flags(draft, their)
    assert any("artifact" in f for f in flags)

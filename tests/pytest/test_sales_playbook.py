"""Inbound playbook: intent triage and per-intent strategy."""
import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "..", "src"))

from sincor2 import sales_playbook as sp  # noqa: E402


def test_opt_out_is_silent():
    assert sp.classify("Please unsubscribe me from this list.") == "unsubscribe"
    assert sp.auto_reply_allowed("unsubscribe") is False


def test_not_interested_never_gets_pitched():
    assert sp.classify("No thanks, not interested.") == "not_interested"
    d = sp.directive("not_interested")
    assert "no pitch" in d.lower() and "no question back" in d.lower()
    assert "https://getsincor.com/venom/review" not in d.split("\n")[1]


def test_pricing_gets_price_and_link():
    assert sp.classify("How much is this?", "Re: Payment flow review") == "pricing"
    d = sp.directive("pricing")
    assert "$497" in d and "getsincor.com/venom/review" in d


def test_what_is_this_and_who_are_you():
    assert sp.classify("Who is this and why are you emailing me?") == "what_is_this"


def test_timing_later_and_referral():
    assert sp.classify("Can you circle back after the holidays?") == "timing_later"
    assert sp.classify("Wrong person, our CISO handles this.") == "refer_other"


def test_interested_beats_generic_words():
    assert sp.classify("Yes, interested, send details please") == "interested"


def test_unsubscribe_wins_over_other_words():
    assert sp.classify("Interesting, but unsubscribe me. No thanks.") == "unsubscribe"


def test_default_question_directive_is_used():
    d = sp.directive("unknown-intent")
    assert "Playbook intent: unknown-intent" in d and "$497" in d

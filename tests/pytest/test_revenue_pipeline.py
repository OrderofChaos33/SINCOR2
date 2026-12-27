"""Revenue pipeline unit tests: leads, referrals, rewards ledger, mail safety.

The store starts with a free scan and a contact form, both of which now
have to leave a durable, auditable trace. These tests pin that contract
and the founder-safe boundaries: no mail is sent without a key, rewards
are store credit with hard caps, recursion is one level deep, and the
event log is tamper-evident.
"""
from __future__ import annotations

import sqlite3

import pytest

from sincor2 import lead_notify, revenue_pipeline as rp


@pytest.fixture(autouse=True)
def _fresh_pipeline(tmp_path, monkeypatch):
    monkeypatch.setenv("SINCOR_DATA_DIR", str(tmp_path / "rp"))
    monkeypatch.delenv("RESEND_API_KEY", raising=False)
    monkeypatch.delenv("SINCOR_REVENUE_PIPELINE", raising=False)
    monkeypatch.delenv("SINCOR_POSTAL_ADDRESS", raising=False)
    rp.reset_rate_limiter()
    yield


def _ref(email="owner@acme-robotics.io"):
    ref, err = rp.create_referral(email)
    assert err == "" and ref and ref["code"]
    return ref


# ---------------------------------------------------------------- validation


def test_valid_email_rejects_junk_and_disposable():
    assert rp.valid_email("Buyer@Acme-robotics.io")
    assert not rp.valid_email("")
    assert not rp.valid_email("no-at-sign")
    assert not rp.valid_email("a@example.com")
    assert not rp.valid_email("a@mailinator.com")
    assert not rp.valid_email("x@y")
    assert rp.normalize_email("  BUYER@Acme.io ") == "buyer@acme.io"


def test_mask_email_hides_local_part():
    assert rp.mask_email("catherine@acme.io") == "ca***@acme.io"
    assert rp.mask_email("a@acme.io") == "a***@acme.io"
    assert rp.mask_email("nope") == ""


# ---------------------------------------------------------------------- leads


def test_record_lead_stores_and_dedupes():
    lead_id, err = rp.record_lead("sales_inquiry", "buyer@acme.io", name="A" * 500, detail="m" * 9000)
    assert err == "" and lead_id
    lead = rp.get_lead(lead_id)
    assert len(lead["name"]) == 80
    assert len(lead["detail"]) == 4000
    assert lead["status"] == "new"
    again, err = rp.record_lead("sales_inquiry", "buyer@acme.io", detail="x" * 4500)
    assert again == lead_id and err == ""
    assert rp.lead_count() == 1
    # On an equal-length refresh the original text is kept (longest wins).
    assert rp.get_lead(lead_id)["detail"] == "m" * 4000


def test_record_lead_validation():
    assert rp.record_lead("bogus", "a@acme.io")[1] == "invalid_kind"
    assert rp.record_lead("scan_result", "bad")[1] == "invalid_email"
    # Unknown referral codes are dropped, never stored as attribution.
    lead_id, err = rp.record_lead("scan_result", "b@acme.io", ref_code="ZZZZZZ", rating="f")
    assert err == ""
    lead = rp.get_lead(lead_id)
    assert lead["ref_code"] == "" and lead["rating"] == "F"


def test_record_lead_attribution_counts_signup_once():
    ref = _ref()
    rp.record_lead("scan_result", "scan@acme.io", ref_code=ref["code"], rating="C")
    rp.record_lead("sales_inquiry", "scan@acme.io", ref_code=ref["code"])
    got = rp.get_referral(ref["code"])
    assert got["signups"] == 1


def test_pipeline_switch_disables_writes():
    import os
    os.environ["SINCOR_REVENUE_PIPELINE"] = "0"
    try:
        assert rp.enabled() is False
        assert rp.record_lead("sales_inquiry", "c@acme.io") == (None, "pipeline_disabled")
        assert rp.create_referral("owner@acme.io") == (None, "pipeline_disabled")
    finally:
        del os.environ["SINCOR_REVENUE_PIPELINE"]


# ------------------------------------------------------------------ referrals


def test_create_referral_is_idempotent_and_code_is_safe():
    a = _ref("owner@acme.io")
    b = _ref("OWNER@acme.io")
    assert a["code"] == b["code"]
    assert rp.valid_code(a["code"]) and len(a["code"]) == 6
    assert rp.create_referral("bad-email")[1] == "invalid_email"


def test_click_unknown_or_blocked_code_is_ignored():
    assert rp.record_click("ZZZZZZ") is False
    ref = _ref()
    assert rp.record_click(ref["code"].lower()) is True
    assert rp.get_referral(ref["code"])["clicks"] == 1
    rp.mark_reward(ref["code"], "blocked", note="test")
    assert rp.record_click(ref["code"]) is False
    assert rp.verify_chain(ref["code"])


def test_chain_detects_tampering():
    ref = _ref()
    rp.record_click(ref["code"])
    assert rp.verify_chain() is True
    conn = sqlite3.connect(str(rp._db_path()))
    conn.execute("UPDATE referral_events SET meta = '{\"x\":1}' WHERE event = 'click'")
    conn.commit()
    conn.close()
    assert rp.verify_chain() is False


# -------------------------------------------------------------------- rewards


def test_credit_formula_floor_and_caps(monkeypatch):
    assert rp.credit_for_payment(349_999, 10, 250_000, 350_000) == 0
    assert rp.credit_for_payment(350_000, 10, 250_000, 350_000) == 35_000
    assert rp.credit_for_payment(9_500_000, 10, 250_000, 350_000) == 250_000
    assert rp.credit_for_payment(-5, 10, 250_000, 350_000) == 0
    monkeypatch.setenv("SINCOR_REWARD_DIRECT_PCT", "25")
    monkeypatch.setenv("SINCOR_REWARD_DIRECT_CAP_USD", "500")
    pol = rp.reward_policy()
    assert pol["direct_pct"] == 25 and pol["direct_cap_cents"] == 50_000


def test_credit_engagement_first_payment_only():
    # RETIRED Dec 27, 2026: credit_engagement credits nothing and
    # records nothing; the Partner Program replaced the scheme.
    ref = _ref()
    out = rp.credit_engagement(ref["code"], 3_500_00)
    assert out["direct_cents"] == 0 and out["second_cents"] == 0
    assert out["retired"] == 1
    assert rp.credit_engagement(ref["code"], 9_500_00)["direct_cents"] == 0
    got = rp.get_referral(ref["code"])
    assert got["paid_engagements"] == 0 and got["credited_cents"] == 0
    assert rp.verify_chain(ref["code"]) is True


def test_second_degree_credit_recurses_one_level_only():
    # RETIRED: no second-degree (or any) credit is ever produced.
    up = _ref("first@acme.io")
    down = _ref("second@acme.io")
    rp.record_lead("sales_inquiry", "second@acme.io", ref_code=up["code"])
    out = rp.credit_engagement(down["code"], 10_000_00)
    assert out["direct_cents"] == 0 and out["second_cents"] == 0
    assert rp.get_referral(up["code"])["credited_cents"] == 0
    third = _ref("third@acme.io")
    rp.record_lead("sales_inquiry", "third@acme.io", ref_code=down["code"])
    out = rp.credit_engagement(third["code"], 10_000_00)
    assert rp.get_referral(up["code"])["credited_cents"] == 0
    assert out["direct_cents"] == 0 and out["second_cents"] == 0


def test_reward_events_and_stats():
    # mark_reward still appends founder events to the historical
    # ledger; the retired credit engine contributes nothing.
    ref = _ref()
    rp.credit_engagement(ref["code"], 3_500_00)
    assert rp.mark_reward(ref["code"], "reward_approved", 35_000, "founder") is True
    assert rp.mark_reward(ref["code"], "reward_paid", 35_000, "applied to invoice") is True
    assert rp.mark_reward(ref["code"], "nonsense") is False
    assert rp.mark_reward("ZZZZZZ", "reward_paid") is False
    s = rp.stats()
    assert s["referrals"] == 1 and s["reward_pending_cents"] == 0
    assert s["reward_approved_cents"] == 35_000


def test_leaderboard_masks_owner():
    ref = _ref("catherine@acme.io")
    rp.record_click(ref["code"])
    board = rp.leaderboard(5)
    assert board[0]["owner"] == "ca***@acme.io"
    assert "catherine" not in str(board)


# ------------------------------------------------------------------ rate limit


def test_rate_limiter_window_and_isolation():
    assert rp.rate_ok("ip1", 2, 60) and rp.rate_ok("ip1", 2, 60)
    assert rp.rate_ok("ip1", 2, 60) is False
    assert rp.rate_ok("ip2", 2, 60) is True
    rp.reset_rate_limiter()
    assert rp.rate_ok("ip1", 2, 60) is True


# -------------------------------------------------------------------- mailing


def test_send_email_skips_without_key_and_records():
    res = lead_notify.send_email("buyer@acme.io", "s", "t", "test")
    assert res == {"status": "skipped", "reason": "no_api_key"}
    assert rp.emails_sent_today() == 0


def test_send_email_honours_suppression(monkeypatch):
    from sincor2 import comms_compliance

    comms_compliance.suppress("buyer@acme.io", "unsubscribe")
    res = lead_notify.send_email("buyer@acme.io", "s", "t", "test")
    assert res["reason"] == "suppressed"


def test_process_lead_marks_notified_and_ack():
    lead_id, _ = rp.record_lead("scan_result", "buyer@acme.io", rating="D")
    out = lead_notify.process_lead(lead_id)
    assert out == {"owner": "skipped", "ack": "skipped"}
    lead = rp.get_lead(lead_id)
    assert lead["ack_sent"] == 0 and lead["notified"] == 0


def test_send_email_never_raises_on_sdk_error(monkeypatch):
    import resend

    def boom(*a, **k):
        raise RuntimeError("network down")

    monkeypatch.setenv("RESEND_API_KEY", "re_test_key")
    monkeypatch.setattr(resend.Emails, "send", staticmethod(boom))
    res = lead_notify.send_email("buyer@acme.io", "s", "t", "test")
    assert res["status"] == "failed"


def test_send_email_sends_when_key_present(monkeypatch):
    import resend

    sent = {}

    def fake_send(params):
        sent.update(params)
        return {"id": "msg_123"}

    monkeypatch.setenv("RESEND_API_KEY", "re_test_key")
    monkeypatch.setenv("SINCOR_POSTAL_ADDRESS", "1 Main St, Springfield")
    monkeypatch.setattr(resend.Emails, "send", staticmethod(fake_send))
    res = lead_notify.send_email("buyer@acme.io", "Your code", "hello", "test")
    assert res == {"status": "sent", "id": "msg_123"}
    assert "Springfield" in sent["text"]
    assert "Unsubscribe:" in sent["text"]
    assert rp.emails_sent_today() == 1


# ------------------------------------------------------- W-263 / W-262


def test_chain_detects_tail_truncation():
    """W-263: deleting the newest event (the payout record) breaks verify."""
    ref = _ref("victim@acme.io")
    rp.credit_engagement(ref["code"], 3_500_00, payment_ref="v-1")
    rp.mark_reward(ref["code"], "reward_approved", 35_000, "ok")
    rp.mark_reward(ref["code"], "reward_paid", 35_000, "paid out")
    assert rp.verify_chain(ref["code"]) is True
    assert rp.verify_chain() is True
    conn = sqlite3.connect(str(rp._db_path()))
    n = conn.execute(
        "DELETE FROM referral_events WHERE code = ? AND event = 'reward_paid'",
        (ref["code"],),
    ).rowcount
    conn.commit()
    conn.close()
    assert n == 1
    assert rp.verify_chain(ref["code"]) is False
    assert rp.verify_chain() is False


def test_chain_detects_tail_truncation_with_heads_wipe():
    """W-264: tail deletion PLUS a wiped heads table must still fail.

    The W-263 anchor held against tail deletion alone, but _connect
    backfilled heads from the surviving rows whenever the heads table
    was empty, so wiping referral_chain_heads re-anchored the truncated
    chain. Heads are never backfilled on connect now.
    """
    ref = _ref("wiped@acme.io")
    rp.credit_engagement(ref["code"], 3_500_00, payment_ref="w-1")
    rp.mark_reward(ref["code"], "reward_approved", 35_000, "ok")
    rp.mark_reward(ref["code"], "reward_paid", 35_000, "paid out")
    assert rp.verify_chain(ref["code"]) is True
    conn = sqlite3.connect(str(rp._db_path()))
    n = conn.execute(
        "DELETE FROM referral_events WHERE code = ? AND event = 'reward_paid'",
        (ref["code"],),
    ).rowcount
    conn.execute("DELETE FROM referral_chain_heads")
    conn.commit()
    conn.close()
    assert n == 1
    assert rp.verify_chain(ref["code"]) is False
    assert rp.verify_chain() is False


def test_heads_wipe_alone_fails_closed_until_explicit_migration():
    """W-264: an empty heads table fails closed; only the explicit
    migration may re-establish heads, and then only from intact rows."""
    ref = _ref("legacy@acme.io")
    rp.record_click(ref["code"])
    assert rp.verify_chain() is True
    conn = sqlite3.connect(str(rp._db_path()))
    conn.execute("DELETE FROM referral_chain_heads")
    conn.commit()
    conn.close()
    # verify_chain itself calls _connect; it must not re-anchor.
    assert rp.verify_chain(ref["code"]) is False
    assert rp.verify_chain() is False
    # The operator-run migration fills the missing head from the intact
    # event rows, and verification passes again.
    assert rp.migrate_chain_heads() == 1
    assert rp.verify_chain(ref["code"]) is True
    assert rp.verify_chain() is True
    # A second run is a no-op: every code already has a head.
    assert rp.migrate_chain_heads() == 0


def test_migration_never_overwrites_existing_head():
    """W-264: the migration fills gaps only — a surviving head that no
    longer matches the events keeps failing verification afterwards."""
    ref = _ref("anchor@acme.io")
    rp.record_click(ref["code"])
    rp.credit_engagement(ref["code"], 3_500_00, payment_ref="a-1")
    assert rp.verify_chain() is True
    conn = sqlite3.connect(str(rp._db_path()))
    conn.execute(
        "DELETE FROM referral_events WHERE id = "
        "(SELECT MAX(id) FROM referral_events WHERE code = ?)",
        (ref["code"],),
    )
    conn.commit()
    conn.close()
    assert rp.verify_chain(ref["code"]) is False
    assert rp.migrate_chain_heads() == 0
    assert rp.verify_chain(ref["code"]) is False


def test_chain_detects_whole_code_truncation():
    """W-263: deleting every event of a code leaves a dangling head."""
    ref = _ref("gone@acme.io")
    rp.record_click(ref["code"])
    assert rp.verify_chain() is True
    conn = sqlite3.connect(str(rp._db_path()))
    conn.execute("DELETE FROM referral_events WHERE code = ?", (ref["code"],))
    conn.commit()
    conn.close()
    assert rp.verify_chain(ref["code"]) is False
    assert rp.verify_chain() is False


def test_second_level_slot_consumed_and_capped():
    """RETIRED: the second-level tier no longer exists — no downline
    credit of any level is produced, and the policy reports 0% / $0."""
    up = _ref("up@acme.io")
    total_second = 0
    for i in range(10):
        email = f"referrer{i}@acme.io"
        rp.record_lead("referral_join", email, ref_code=up["code"])
        down = _ref(email)
        out = rp.credit_engagement(down["code"], 3_500_00, payment_ref=f"pay-{i}")
        total_second += out["second_cents"]
    pol = rp.reward_policy()
    assert pol["second_pct"] == 0 and pol["second_cap_cents"] == 0
    assert total_second == 0
    got = rp.get_referral(up["code"])
    assert got["second_credits"] == 0
    assert got["second_credited_cents"] == 0
    assert got["credited_cents"] == 0
    out = rp.credit_engagement(up["code"], 3_500_00, payment_ref="up-own")
    assert out["direct_cents"] == 0
    assert rp.verify_chain() is True


def test_second_level_lifetime_cap_binds_across_engagements(monkeypatch):
    """RETIRED: no second-level credit exists to cap; env cannot revive it."""
    monkeypatch.setenv("SINCOR_REWARD_SECOND_CAP_USD", "100")
    up = _ref("cap@acme.io")
    total = 0
    for i in range(3):
        email = f"capdown{i}@acme.io"
        rp.record_lead("referral_join", email, ref_code=up["code"])
        down = _ref(email)
        total += rp.credit_engagement(
            down["code"], 3_500_00, payment_ref=f"cap-{i}"
        )["second_cents"]
    assert total == 0
    assert rp.get_referral(up["code"])["second_credited_cents"] == 0
    assert rp.reward_policy()["second_cap_cents"] == 0


def test_self_referral_linked_email_spelling_blocked():
    """RETIRED: no credit exists at either level, for any operator."""
    up = _ref("operator@acme.io")
    rp.record_lead("referral_join", "operator+shop@acme.io", ref_code=up["code"])
    down = _ref("operator+shop@acme.io")
    out = rp.credit_engagement(down["code"], 3_500_00, payment_ref="self-1")
    assert out["direct_cents"] == 0
    assert out["second_cents"] == 0
    assert rp.get_referral(up["code"])["credited_cents"] == 0


def test_self_referral_gmail_dot_variant_blocked():
    """RETIRED: no credit exists at either level, for any operator."""
    up = _ref("operator@gmail.com")
    rp.record_lead("referral_join", "o.p.e.r.a.t.o.r@googlemail.com", ref_code=up["code"])
    down = _ref("o.p.e.r.a.t.o.r@googlemail.com")
    out = rp.credit_engagement(down["code"], 3_500_00, payment_ref="self-2")
    assert out["direct_cents"] == 0
    assert out["second_cents"] == 0


def test_self_referral_same_payment_ref_blocked():
    """RETIRED: no credit exists at either level, for any operator."""
    up = _ref("payer-one@acme.io")
    rp.record_lead("referral_join", "payer-two@other.io", ref_code=up["code"])
    down = _ref("payer-two@other.io")
    rp.credit_engagement(up["code"], 3_500_00, payment_ref="shared-ref")
    out = rp.credit_engagement(down["code"], 3_500_00, payment_ref="shared-ref")
    assert out["direct_cents"] == 0
    assert out["second_cents"] == 0


def test_second_level_still_pays_distinct_operators():
    """RETIRED (Court, Dec 27, 2026): the second level is gone entirely —
    distinct operators earn nothing at level 2 because level 2 no longer
    exists. Partner earnings live in the Partner Program only."""
    up = _ref("alice@acme.io")
    rp.record_lead("referral_join", "bob@other.io", ref_code=up["code"])
    down = _ref("bob@other.io")
    out = rp.credit_engagement(down["code"], 3_500_00, payment_ref="real-1")
    assert out["second_cents"] == 0
    assert rp.get_referral(up["code"])["second_credits"] == 0

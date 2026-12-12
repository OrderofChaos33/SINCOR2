"""Post-sale care sender (~/workspace/crm/crm_postsale_send.py).

Before this module, crm_sync.derive_postsale computed the care
cadence (+2d delivery, +14d satisfaction, +30d next-step, +90d
quarterly, ANTIVENOM renewal prompts) but nothing ever sent it.
These tests pin the sender against a throwaway CRM: due items send
exactly once, sent check-ins are marked done in the record (so the
next sync preserves the completion), prompts dedupe through the
sent log, and do-not-contact records are never mailed.
"""

import importlib.util
import json
import sys
from pathlib import Path

import pytest

CRM_DIR = Path.home() / "workspace" / "crm"
sys.path.insert(0, str(CRM_DIR))


def _load(name):
    spec = importlib.util.spec_from_file_location(
        name, CRM_DIR / f"{name}.py")
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


sender_mod = _load("crm_postsale_send")


def _record(email, tier="Pilot", line="VENOM", delivered="2026-12-01",
            **extra):
    rec = {
        "id": email, "email": email, "name": "Jamie Rivera",
        "deal_stage": "closed_won", "customer_stage": "new_customer",
        "product_line": line,
        "customer_since": delivered, "delivered_at": delivered,
        "deliverable_status": "delivered",
        "purchase": {"tier": tier, "purchased_at": delivered,
                     "product_line": line, "delivered_at": delivered},
        "do_not_contact": False, "suppression_flag": False,
        "postsale": None,
    }
    rec.update(extra)
    return rec


@pytest.fixture()
def crm_env(tmp_path):
    crm_path = tmp_path / "crm.json"
    sent_log = tmp_path / "postsale-sent.jsonl"
    cancel_path = tmp_path / "subscription-cancellations.jsonl"
    calls = []

    def fake_sender(payload):
        calls.append(payload)
        return True, "resend-fake-1"

    def write(records):
        crm_path.write_text(json.dumps(
            {"crm_version": 2, "records": records,
             "record_count": len(records)}))

    def read():
        return json.loads(crm_path.read_text())

    return {"crm": str(crm_path), "log": str(sent_log),
            "cancellations": str(cancel_path),
            "calls": calls, "sender": fake_sender,
            "write": write, "read": read}


def _run(env, today):
    return sender_mod.run(crm_path=env["crm"], sent_log=env["log"],
                          today=today, sender=env["sender"],
                          cancellations_path=env["cancellations"])


class TestCheckinCadence:
    def test_delivery_check_sends_once_and_marks_done(self, crm_env):
        crm_env["write"]([_record("buyer@example.com")])
        summary = _run(crm_env, "2026-12-03")  # anchor + 2d
        assert [s["kind"] for s in summary["sent"]] == ["delivery_check"]
        payload = crm_env["calls"][0]
        assert payload["from"] == "Court Jansma <court@getsincor.com>"
        assert payload["to"] == ["buyer@example.com"]
        assert "did the confirmation and the next steps reach you" \
            in payload["text"]

        rec = crm_env["read"]()["records"][0]
        checkins = rec["postsale"]["checkins"]
        assert checkins[0]["done"] is True
        assert "auto-sent" in checkins[0]["note"]

        summary2 = _run(crm_env, "2026-12-03")
        assert summary2["sent"] == []
        assert len(crm_env["calls"]) == 1

    def test_satisfaction_follows_at_14_days(self, crm_env):
        crm_env["write"]([_record("buyer@example.com")])
        _run(crm_env, "2026-12-03")
        summary = _run(crm_env, "2026-12-15")  # anchor + 14d
        assert [s["kind"] for s in summary["sent"]] == ["satisfaction"]
        assert len(crm_env["calls"]) == 2

    def test_pilot_window_prompt_sends_before_close(self, crm_env):
        crm_env["write"]([_record("buyer@example.com")])
        # One send per record per run (Loop M4): drain the earlier
        # check-ins on their own days first.
        _run(crm_env, "2026-12-03")
        _run(crm_env, "2026-12-15")
        # Window closes 2026-12-31 (delivery + 30d); the prompt goes
        # out 3 days ahead, on 2026-12-28.
        summary = _run(crm_env, "2026-12-28")
        kinds = [s["kind"] for s in summary["sent"]]
        assert kinds == ["pilot_credit_window"]
        again = _run(crm_env, "2026-12-29")
        assert "pilot_credit_window" not in [
            s["kind"] for s in again["sent"]]

    def test_prompt_stamp_survives_sent_log_loss(self, crm_env):
        # Loop L3: the prompt is also stamped into the record's
        # manual_events, so losing postsale-sent.jsonl cannot
        # re-send it.
        crm_env["write"]([_record("buyer@example.com")])
        _run(crm_env, "2026-12-03")
        _run(crm_env, "2026-12-15")
        _run(crm_env, "2026-12-28")
        Path(crm_env["log"]).unlink()
        summary = _run(crm_env, "2026-12-29")
        assert "pilot_credit_window" not in [
            s["kind"] for s in summary["sent"]]


class TestAntivenomPrompt:
    def test_renewal_prompt_sends_once(self, crm_env):
        crm_env["write"]([_record(
            "av@example.com", tier="ANTIVENOM Warden",
            line="ANTIVENOM")])
        _run(crm_env, "2026-12-03")   # delivery check first (cap 1/run)
        _run(crm_env, "2026-12-15")   # then satisfaction
        # First renewal 2027-01-01; prompt due 2026-12-25 (7d lead).
        summary = _run(crm_env, "2026-12-25")
        kinds = [s["kind"] for s in summary["sent"]]
        assert kinds == ["antivenom_renewal"]
        body = [c for c in crm_env["calls"]
                if "renews on" in c["text"]][0]["text"]
        assert "January 1, 2027" in body
        again = _run(crm_env, "2026-12-26")
        assert "antivenom_renewal" not in [
            s["kind"] for s in again["sent"]]

    def test_sent_renewal_prompt_does_not_starve_next_sale(
            self, crm_env):
        # Round-2 N2: dedupe runs before the one-per-run cap, so the
        # already-sent renewal prompt cannot block the +30d check-in.
        crm_env["write"]([_record(
            "av@example.com", tier="ANTIVENOM Warden",
            line="ANTIVENOM")])
        _run(crm_env, "2026-12-03")
        _run(crm_env, "2026-12-15")
        _run(crm_env, "2026-12-25")   # renewal prompt goes out
        summary = _run(crm_env, "2026-12-31")
        assert [s["kind"] for s in summary["sent"]] == ["next_sale"]

    def test_cancelled_subscription_gets_no_renewal_prompt(
            self, crm_env):
        # Loop M6: the IPN handler's cancellation line stops the
        # renewal prompts for that subscription.
        crm_env["write"]([_record(
            "av@example.com", tier="ANTIVENOM Warden",
            line="ANTIVENOM")])
        Path(crm_env["cancellations"]).write_text(json.dumps({
            "ts": "2026-12-20T00:00:00", "payer_email": "av@example.com",
            "tier": "ANTIVENOM Warden", "subscr_id": "I-X",
            "event": "subscr_cancel"}) + "\n")
        _run(crm_env, "2026-12-03")
        _run(crm_env, "2026-12-15")
        summary = _run(crm_env, "2026-12-25")
        assert "antivenom_renewal" not in [
            s["kind"] for s in summary["sent"]]
        assert any(s.get("reason") == "subscription_cancelled"
                   for s in summary["skipped"])


class TestBurstCap:
    def test_late_anchor_sends_one_per_run(self, crm_env):
        # Loop M4: a record first processed long after delivery must
        # not receive its whole backlog in one day.
        crm_env["write"]([_record("late@example.com",
                                   delivered="2026-10-01")])
        first = _run(crm_env, "2026-12-20")
        assert [s["kind"] for s in first["sent"]] == ["delivery_check"]
        second = _run(crm_env, "2026-12-20")
        assert [s["kind"] for s in second["sent"]] == ["satisfaction"]
        third = _run(crm_env, "2026-12-20")
        assert [s["kind"] for s in third["sent"]] == ["next_sale"]


class TestPilotPromptGating:
    def test_flagship_buyer_never_gets_pilot_prompt(self, crm_env):
        # Loop H4: the credit-window prompt belongs to Pilot buyers
        # only — a Flagship record on the same VENOM line must never
        # receive it.
        crm_env["write"]([_record("flag@example.com", tier="Flagship")])
        seen = []
        for day in ("2026-12-03", "2026-12-15", "2026-12-28",
                    "2026-12-31", "2027-01-05"):
            seen += [s["kind"] for s in _run(crm_env, day)["sent"]]
        assert "pilot_credit_window" not in seen
        assert "delivery_check" in seen  # the real cadence still runs


class TestDivergenceHealing:
    def test_sent_log_hit_heals_record_and_unblocks_cadence(
            self, crm_env):
        # Round-3 N7: the delivery check was sent (it is in the log)
        # but the record never got its done stamp. The sender must
        # heal the record and move on — not re-select the sent
        # check-in as the record's one send every run, forever.
        crm_env["write"]([_record("buyer@example.com")])
        Path(crm_env["log"]).write_text(json.dumps({
            "record_id": "buyer@example.com",
            "email": "buyer@example.com", "category": "checkin",
            "kind": "delivery_check", "due": "2026-12-03",
            "subject": "Checking in on your VENOM Pilot",
            "resend_id": "x",
            "sent_at": "2026-12-03T09:00:00"}) + "\n")
        summary = _run(crm_env, "2026-12-15")
        assert [s["kind"] for s in summary["sent"]] == ["satisfaction"]
        rec = crm_env["read"]()["records"][0]
        first = rec["postsale"]["checkins"][0]
        assert first["kind"] == "delivery_check"
        assert first["done"] is True
        assert "stamp was lost" in first["note"]


class TestGuards:
    def test_do_not_contact_never_mailed(self, crm_env):
        crm_env["write"]([_record("quiet@example.com",
                                   do_not_contact=True)])
        summary = _run(crm_env, "2026-12-20")
        assert summary["sent"] == []
        assert crm_env["calls"] == []
        assert summary["skipped"]

    def test_dry_run_plans_without_sending(self, crm_env):
        crm_env["write"]([_record("buyer@example.com")])
        summary = sender_mod.run(
            crm_path=crm_env["crm"], sent_log=crm_env["log"],
            today="2026-12-03", dry_run=True,
            sender=crm_env["sender"],
            cancellations_path=crm_env["cancellations"])
        assert [s["kind"] for s in summary["sent"]] == ["delivery_check"]
        assert crm_env["calls"] == []
        rec = crm_env["read"]()["records"][0]
        assert rec["postsale"] is None  # nothing persisted

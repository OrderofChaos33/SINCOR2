"""Operator CLI tests: ledger ops require --confirm; payouts are explicit."""
from __future__ import annotations

import json

import pytest

from sincor2 import revenue_admin, revenue_pipeline as rp


@pytest.fixture(autouse=True)
def _tmp_data(tmp_path, monkeypatch):
    monkeypatch.setenv("SINCOR_DATA_DIR", str(tmp_path / "rp"))
    monkeypatch.delenv("SINCOR_REVENUE_PIPELINE", raising=False)
    yield


def _ref():
    ref, _ = rp.create_referral("owner@acme.io")
    return ref["code"]


def test_stats_and_verify(capsys):
    _ref()
    assert revenue_admin.main(["stats"]) == 0
    out = json.loads(capsys.readouterr().out)
    assert out["referrals"] == 1 and out["chain_intact"] is True
    assert revenue_admin.main(["verify"]) == 0


def test_link_creates_referral(capsys):
    assert revenue_admin.main(["link", "buyer@acme.io"]) == 0
    out = json.loads(capsys.readouterr().out)
    assert out["code"] and rp.get_referral(out["code"])


def test_link_bad_email():
    assert revenue_admin.main(["link", "nope"]) == 2


def test_credit_requires_confirm(capsys):
    code = _ref()
    assert revenue_admin.main(["credit", code, "3500"]) == 3
    assert rp.get_referral(code)["paid_engagements"] == 0
    assert "confirm" in capsys.readouterr().err.lower()


def test_credit_then_approve_then_pay(capsys):
    # RETIRED Dec 27, 2026: the CLI credit command now credits nothing
    # (the rewards scheme was replaced by the Partner Program); the
    # founder approve/pay event appends still work on the historical
    # ledger.
    code = _ref()
    assert revenue_admin.main(["credit", code, "3500", "--ref", "INV-1", "--confirm"]) == 0
    out = json.loads(capsys.readouterr().out)
    assert out["direct_cents"] == 0
    assert rp.stats()["reward_pending_cents"] == 0
    assert revenue_admin.main(["approve", code, "350", "--confirm"]) == 0
    assert revenue_admin.main(["pay", code, "350", "--note", "applied", "--confirm"]) == 0
    s = rp.stats()
    assert s["reward_approved_cents"] == 35_000
    assert rp.verify_chain(code) is True


def test_unknown_code_errors():
    assert revenue_admin.main(["referral", "ZZZZZZ"]) == 2
    assert revenue_admin.main(["approve", "ZZZZZZ", "1", "--confirm"]) == 2


def test_block_requires_confirm_and_blocks_clicks():
    code = _ref()
    assert revenue_admin.main(["block", code, "--reason", "x"]) == 3
    assert revenue_admin.main(["block", code, "--reason", "self referral", "--confirm"]) == 0
    assert rp.record_click(code) is False


def test_export_only_consented_kinds(tmp_path, capsys):
    rp.record_lead("sales_inquiry", "inquiry@acme.io")
    rp.record_lead("scan_result", "scan@acme.io", rating="C")
    rp.record_lead("referral_join", "ref@acme.io")
    out = tmp_path / "leads.csv"
    assert revenue_admin.main(["export", "--out", str(out)]) == 0
    body = out.read_text()
    assert "scan@acme.io" in body and "ref@acme.io" in body
    assert "inquiry@acme.io" not in body
    assert body.startswith("email,kind")

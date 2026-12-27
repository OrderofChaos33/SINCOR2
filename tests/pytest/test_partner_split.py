"""Partner referral fee-split tests (Dec 27, 2026 build).

Pins the Court-ordered mechanics:
  * a split cannot occur for an unapproved partner,
  * a sale cannot double-pay (idempotent split + single-claim dispatch),
  * the accountability ledger is append-only (DB triggers + hash chain),
  * verification checks gate approval (terms, OFAC, destination),
  * tax form gates payout, not approval,
  * PayPal payouts queue with a surfaced reason while the Payouts
    permission gate is closed, and dispatch when it opens,
  * x402 payouts queue with a surfaced reason while no executor is
    armed, and confirm with a tx hash when one is injected,
  * reversals net against future commissions,
  * /rewards is retired and /partners copy carries no earnings claims.
"""
from __future__ import annotations

import os
import sqlite3

import pytest


@pytest.fixture()
def partner_env(tmp_path, monkeypatch):
    monkeypatch.setenv("SINCOR_PARTNER_DB", str(tmp_path / "partner.db"))
    from sincor2 import partner_program

    partner_program.set_screener(
        lambda name, wallet: {"name": "clear",
                              "wallet": "clear" if wallet else "unknown",
                              "detail": ""})
    partner_program.set_paypal_client_factory(None)
    partner_program.set_x402_executor(None)
    monkeypatch.delenv("SINCOR_PAYPAL_PAYOUTS_APPROVED", raising=False)
    monkeypatch.delenv("SINCOR_PARTNER_PAYOUT_EXECUTOR", raising=False)
    yield partner_program
    partner_program.set_screener(None)


def _register(pp, **overrides):
    kwargs = dict(
        application_id=None, email="pat@partner.example",
        full_name="Pat Partner", company="Partner Co",
        payout_email="pat@partner.example",
        wallet_address="0x1111111111111111111111111111111111111111",
        terms_accepted=True, payouts_opt_in=True, sanctions_attested=True,
    )
    kwargs.update(overrides)
    return pp.register_application(**kwargs)


def _approved(pp, **overrides):
    partner = _register(pp, **overrides)
    outcome = pp.approve_partner(partner["partner_id"])
    assert outcome["ok"], outcome
    return pp.get_partner(partner["partner_id"])


# ---------------------------------------------------------------------------
# Approval gating
# ---------------------------------------------------------------------------

def test_split_cannot_occur_for_unapproved_partner(partner_env):
    pp = partner_env
    partner = _register(pp)  # status: applied, never approved
    out = pp.on_sale_settled(rail="paypal", sale_ref="ORDER-1",
                             gross_cents=350_000,
                             partner_code=partner["code"],
                             buyer_email="buyer@acme.example")
    assert out["split"] is None
    assert out["reason"].startswith("partner_not_approved")
    assert pp.list_payouts() == []
    from sincor2 import partner_ledger
    events = partner_ledger.list_events(sale_ref="ORDER-1")
    assert [e["event_type"] for e in events] == ["sale_attribution_failed"]


def test_unknown_code_records_failure_no_split(partner_env):
    pp = partner_env
    out = pp.on_sale_settled(rail="paypal", sale_ref="ORDER-2",
                             gross_cents=100_000, partner_code="SIN-NOPE99")
    assert out["split"] is None
    assert out["reason"] == "unknown_partner_code"
    assert pp.list_payouts() == []


def test_no_code_no_split_no_event(partner_env):
    pp = partner_env
    out = pp.on_sale_settled(rail="paypal", sale_ref="ORDER-3",
                             gross_cents=100_000, partner_code="")
    assert out["split"] is None
    assert out["reason"] == "no partner code on the sale"


def test_self_referral_blocked(partner_env):
    pp = partner_env
    partner = _approved(pp)
    out = pp.on_sale_settled(rail="paypal", sale_ref="ORDER-4",
                             gross_cents=350_000,
                             partner_code=partner["code"],
                             buyer_email="pat@partner.example")
    assert out["split"] is None
    assert out["reason"] == "self_referral_blocked"
    assert pp.list_payouts() == []


def test_approval_blocked_without_terms(partner_env):
    pp = partner_env
    partner = _register(pp, terms_accepted=False)
    outcome = pp.approve_partner(partner["partner_id"])
    assert not outcome["ok"]
    assert outcome["checks"]["terms_accepted"]["result"] == "fail"
    assert pp.get_partner(partner["partner_id"])["status"] != "approved"


def test_approval_blocked_without_payout_destination(partner_env):
    pp = partner_env
    partner = _register(pp, payout_email="", wallet_address="")
    outcome = pp.approve_partner(partner["partner_id"])
    assert not outcome["ok"]
    assert outcome["checks"]["payout_destination"]["result"] == "fail"


def test_ofac_flag_blocks_approval(partner_env):
    pp = partner_env
    pp.set_screener(lambda name, wallet: {"name": "flagged",
                                          "wallet": "clear", "detail": ""})
    partner = _register(pp)
    outcome = pp.approve_partner(partner["partner_id"])
    assert not outcome["ok"]
    assert outcome["checks"]["ofac_name_screen"]["result"] == "fail"


def test_ofac_unknown_stays_pending_not_approved(partner_env):
    pp = partner_env
    pp.set_screener(lambda name, wallet: {"name": "unknown",
                                          "wallet": "unknown", "detail": ""})
    partner = _register(pp)
    outcome = pp.approve_partner(partner["partner_id"])
    assert not outcome["ok"]
    assert outcome["checks"]["ofac_name_screen"]["result"] == "pending"
    assert pp.get_partner(partner["partner_id"])["status"] == "checks_pending"


def test_every_check_is_recorded_in_ledger(partner_env):
    pp = partner_env
    from sincor2 import partner_ledger
    partner = _approved(pp)
    checks = [e for e in partner_ledger.list_events(
        partner_id=partner["partner_id"])
        if e["event_type"] == "verification_check"]
    names = {e["payload"]["check"] for e in checks}
    assert names == {
        "application_complete", "no_duplicate_partner", "terms_accepted",
        "payouts_opt_in", "ofac_name_screen", "ofac_wallet_screen",
        "payout_destination", "tax_form_on_file",
    }
    types = [e["event_type"] for e in partner_ledger.list_events(
        partner_id=partner["partner_id"])]
    assert "application_received" in types
    assert "referral_code_issued" in types
    assert "partner_approved" in types


# ---------------------------------------------------------------------------
# Splits, queueing, dispatch
# ---------------------------------------------------------------------------

def test_split_math_and_queue_reason_paypal_gate_closed(partner_env):
    pp = partner_env
    partner = _approved(pp)
    pp.record_tax_form(partner["partner_id"])
    out = pp.on_sale_settled(rail="paypal", sale_ref="ORDER-10",
                             gross_cents=350_000,
                             partner_code=partner["code"],
                             buyer_email="buyer@acme.example",
                             rail_ref="CAPTURE-1")
    assert out["split"] == {"partner_share_cents": 35_000,
                            "sincor_share_cents": 315_000}
    payout = out["payout"]
    assert payout["status"] == "queued"
    assert payout["queue_reason"] == "paypal_payouts_permission_unconfirmed"
    from sincor2 import partner_ledger
    types = [e["event_type"] for e in partner_ledger.list_events(
        sale_ref="ORDER-10")]
    assert types == ["sale_attributed", "split_computed", "payout_queued"]


def test_tax_form_gates_payout_not_approval(partner_env, monkeypatch):
    pp = partner_env
    partner = _approved(pp)  # approved with NO tax form on file
    assert partner["tax_form_status"] == "missing"
    out = pp.on_sale_settled(rail="paypal", sale_ref="ORDER-11",
                             gross_cents=350_000,
                             partner_code=partner["code"],
                             buyer_email="buyer@acme.example")
    assert out["payout"]["status"] == "queued"
    assert out["payout"]["queue_reason"] == "tax_form_missing"
    # Recording the form unblocks the queued payout (it then hits the
    # next gate: the PayPal Payouts permission flag).
    pp.record_tax_form(partner["partner_id"])
    payout = pp.list_payouts(partner_id=partner["partner_id"])[0]
    assert payout["queue_reason"] == "paypal_payouts_permission_unconfirmed"


class _FakePayPalClient:
    def __init__(self, create_status="SUCCESS", poll_status="SUCCESS"):
        self.calls = []
        self.create_status = create_status
        self.poll_status = poll_status
        self.raise_on_create = False

    def create_payout(self, *, receiver_email, amount_cents,
                      sender_item_id, note=""):
        if self.raise_on_create:
            raise RuntimeError("transient PayPal error")
        self.calls.append((receiver_email, amount_cents, sender_item_id))
        return {"batch_id": "BATCH-123", "batch_status": self.create_status}

    def get_payout_batch(self, batch_id):
        return {"batch_header": {"payout_batch_id": batch_id,
                                 "batch_status": self.poll_status}}


def test_paypal_dispatch_when_gate_open(partner_env, monkeypatch):
    pp = partner_env
    fake = _FakePayPalClient()
    pp.set_paypal_client_factory(lambda: fake)
    monkeypatch.setenv("SINCOR_PAYPAL_PAYOUTS_APPROVED", "1")
    monkeypatch.setenv("PAYPAL_REST_API_ID", "cid")
    monkeypatch.setenv("PAYPAL_REST_API_SECRET", "secret")
    partner = _approved(pp)
    pp.record_tax_form(partner["partner_id"])
    out = pp.on_sale_settled(rail="paypal", sale_ref="ORDER-12",
                             gross_cents=950_000,
                             partner_code=partner["code"],
                             buyer_email="buyer@acme.example")
    payout = out["payout"]
    assert payout["status"] == "confirmed"
    assert payout["rail_ref"] == "BATCH-123"
    assert fake.calls == [("pat@partner.example", 95_000, payout["payout_id"])]


def test_sale_cannot_double_pay(partner_env, monkeypatch):
    pp = partner_env
    fake = _FakePayPalClient()
    pp.set_paypal_client_factory(lambda: fake)
    monkeypatch.setenv("SINCOR_PAYPAL_PAYOUTS_APPROVED", "1")
    monkeypatch.setenv("PAYPAL_REST_API_ID", "cid")
    monkeypatch.setenv("PAYPAL_REST_API_SECRET", "secret")
    partner = _approved(pp)
    pp.record_tax_form(partner["partner_id"])
    kwargs = dict(rail="paypal", sale_ref="ORDER-13", gross_cents=350_000,
                  partner_code=partner["code"],
                  buyer_email="buyer@acme.example")
    first = pp.on_sale_settled(**kwargs)
    second = pp.on_sale_settled(**kwargs)
    assert second.get("duplicate") is True
    assert len(pp.list_payouts()) == 1
    assert len(fake.calls) == 1
    # Re-dispatching a confirmed payout is a no-op too.
    again = pp.dispatch_payout(first["payout"]["payout_id"])
    assert again["payout"]["status"] == "confirmed"
    assert len(fake.calls) == 1


def test_x402_queues_without_executor_then_confirms_with_one(partner_env):
    pp = partner_env
    partner = _approved(pp)
    pp.record_tax_form(partner["partner_id"])
    out = pp.on_sale_settled(rail="x402", sale_ref="CHAL-1",
                             gross_cents=350_000,
                             partner_code=partner["code"],
                             buyer_email="buyer@acme.example",
                             rail_ref="0xtx")
    assert out["payout"]["status"] == "queued"
    assert out["payout"]["queue_reason"] == "x402_executor_not_configured"

    calls = []

    def executor(*, wallet_address, amount_cents, sale_ref, payout_id):
        calls.append((wallet_address, amount_cents, sale_ref))
        return {"tx_hash": "0xdeadbeef"}

    pp.set_x402_executor(executor)
    result = pp.dispatch_payout(out["payout"]["payout_id"])
    assert result["payout"]["status"] == "confirmed"
    assert result["payout"]["rail_ref"] == "0xdeadbeef"
    assert calls == [("0x1111111111111111111111111111111111111111",
                      35_000, "CHAL-1")]


def test_monthly_cadence_holds_until_monthly_run(partner_env, monkeypatch):
    pp = partner_env
    fake = _FakePayPalClient()
    pp.set_paypal_client_factory(lambda: fake)
    monkeypatch.setenv("SINCOR_PAYPAL_PAYOUTS_APPROVED", "1")
    monkeypatch.setenv("PAYPAL_REST_API_ID", "cid")
    monkeypatch.setenv("PAYPAL_REST_API_SECRET", "secret")
    partner = _approved(pp, payout_cadence="monthly",
                        email="monthly@partner.example")
    pp.record_tax_form(partner["partner_id"])
    out = pp.on_sale_settled(rail="paypal", sale_ref="ORDER-14",
                             gross_cents=350_000,
                             partner_code=partner["code"],
                             buyer_email="buyer@acme.example")
    assert out["payout"]["status"] == "queued"
    assert out["payout"]["queue_reason"] == "monthly_cadence"
    assert fake.calls == []
    pp.run_monthly_payouts()
    payout = pp.list_payouts(partner_id=partner["partner_id"])[0]
    assert payout["status"] == "confirmed"
    assert len(fake.calls) == 1
    # Cadence restored after the run.
    assert pp.get_partner(partner["partner_id"])["payout_cadence"] == "monthly"


# ---------------------------------------------------------------------------
# Reversals / netting
# ---------------------------------------------------------------------------

def test_reversal_of_paid_sale_nets_against_future(partner_env, monkeypatch):
    pp = partner_env
    fake = _FakePayPalClient()
    pp.set_paypal_client_factory(lambda: fake)
    monkeypatch.setenv("SINCOR_PAYPAL_PAYOUTS_APPROVED", "1")
    monkeypatch.setenv("PAYPAL_REST_API_ID", "cid")
    monkeypatch.setenv("PAYPAL_REST_API_SECRET", "secret")
    partner = _approved(pp)
    pp.record_tax_form(partner["partner_id"])
    pp.on_sale_settled(rail="paypal", sale_ref="ORDER-20",
                       gross_cents=350_000, partner_code=partner["code"],
                       buyer_email="buyer@acme.example")
    assert pp.partner_balance_cents(partner["partner_id"]) == 0  # paid out
    rev = pp.record_reversal(sale_ref="ORDER-20", reason="refund")
    assert rev["ok"]
    assert pp.partner_balance_cents(partner["partner_id"]) == -35_000
    # Next sale's share is fully netted: payout queues, nothing dispatches.
    out = pp.on_sale_settled(rail="paypal", sale_ref="ORDER-21",
                             gross_cents=350_000,
                             partner_code=partner["code"],
                             buyer_email="buyer@acme.example")
    assert out["payout"]["status"] == "queued"
    assert out["payout"]["queue_reason"] == "balance_netted_against_reversals"
    assert len(fake.calls) == 1  # only the first sale ever dispatched
    # Double reversal is a no-op.
    assert pp.record_reversal(sale_ref="ORDER-20")["duplicate"] is True


def test_reversal_cancels_queued_payout(partner_env):
    pp = partner_env
    partner = _approved(pp)
    pp.record_tax_form(partner["partner_id"])
    pp.on_sale_settled(rail="paypal", sale_ref="ORDER-22",
                       gross_cents=350_000, partner_code=partner["code"],
                       buyer_email="buyer@acme.example")
    pp.record_reversal(sale_ref="ORDER-22", reason="chargeback")
    payout = pp.list_payouts(partner_id=partner["partner_id"])[0]
    assert payout["status"] == "failed"
    assert payout["queue_reason"] == "sale_reversed"


# ---------------------------------------------------------------------------
# Ledger append-only + statement + reconciliation
# ---------------------------------------------------------------------------

def test_ledger_is_append_only_and_chain_verifies(partner_env):
    pp = partner_env
    from sincor2 import partner_ledger
    partner = _approved(pp)
    assert partner_ledger.verify_chain() is True
    db = partner_ledger.ledger_db_path()
    conn = sqlite3.connect(str(db))
    try:
        with pytest.raises(sqlite3.Error):
            conn.execute(
                "UPDATE partner_events SET event_type = 'x'"
                " WHERE event_type = 'partner_approved'")
        with pytest.raises(sqlite3.Error):
            conn.execute("DELETE FROM partner_events")
    finally:
        conn.close()
    assert partner_ledger.verify_chain() is True


def test_ledger_tamper_breaks_chain(partner_env, tmp_path):
    pp = partner_env
    from sincor2 import partner_ledger
    partner = _approved(pp)
    db = partner_ledger.ledger_db_path()
    conn = sqlite3.connect(str(db))
    try:
        conn.execute("DROP TRIGGER partner_events_no_update")
        conn.execute(
            "UPDATE partner_events SET payload = '{}'"
            " WHERE event_type = 'partner_approved'")
        conn.commit()
    finally:
        conn.close()
    assert partner_ledger.verify_chain() is False


def test_statement_shows_sales_paid_pending(partner_env):
    pp = partner_env
    partner = _approved(pp)
    pp.record_tax_form(partner["partner_id"])
    pp.on_sale_settled(rail="paypal", sale_ref="ORDER-30",
                       gross_cents=350_000, partner_code=partner["code"],
                       buyer_email="buyer@acme.example")
    statement = pp.partner_statement(partner["partner_id"])
    assert statement["totals"]["partner_share_cents"] == 35_000
    assert statement["totals"]["paid_cents"] == 0
    assert statement["pending"][0]["reason"] == \
        "paypal_payouts_permission_unconfirmed"
    assert statement["sales"][0]["sale_ref"] == "ORDER-30"
    assert statement["chain_valid"] is True


def test_reconcile_clean_after_split(partner_env):
    pp = partner_env
    partner = _approved(pp)
    pp.record_tax_form(partner["partner_id"])
    pp.on_sale_settled(rail="paypal", sale_ref="ORDER-31",
                       gross_cents=350_000, partner_code=partner["code"],
                       buyer_email="buyer@acme.example")
    report = pp.reconcile()
    assert report["ledger_chain_valid"] is True
    assert report["splits_recorded"] == 1
    assert report["split_total_partner_cents"] == 35_000
    assert report["discrepancies"] == []


def test_tax_threshold_flag_at_2000_paid(partner_env, monkeypatch):
    pp = partner_env
    fake = _FakePayPalClient()
    pp.set_paypal_client_factory(lambda: fake)
    monkeypatch.setenv("SINCOR_PAYPAL_PAYOUTS_APPROVED", "1")
    monkeypatch.setenv("PAYPAL_REST_API_ID", "cid")
    monkeypatch.setenv("PAYPAL_REST_API_SECRET", "secret")
    partner = _approved(pp)
    pp.record_tax_form(partner["partner_id"])
    # $21,000 gross -> $2,100 partner share, over the $2,000 threshold.
    pp.on_sale_settled(rail="paypal", sale_ref="ORDER-32",
                       gross_cents=2_100_000, partner_code=partner["code"],
                       buyer_email="buyer@acme.example")
    from sincor2 import partner_ledger
    flags = [e for e in partner_ledger.list_events(
        partner_id=partner["partner_id"])
        if e["event_type"] == "tax_threshold_flagged"]
    assert len(flags) == 1
    assert flags[0]["payload"]["threshold_cents"] == 200_000


# ---------------------------------------------------------------------------
# HTTP surface
# ---------------------------------------------------------------------------

@pytest.fixture(scope="module")
def client():
    from sincor2.mvp_app import app

    app.config.update(TESTING=True)
    return app.test_client()


def _admin_headers():
    return {"X-Admin-Key": os.environ.get("ADMIN_PASSWORD", "")}


def test_admin_endpoints_require_key(client, partner_env):
    assert client.get("/api/admin/partners").status_code == 403
    assert client.get("/api/admin/partners/reconcile").status_code == 403


def test_apply_approve_statement_flow(client, partner_env, tmp_path,
                                      monkeypatch):
    from sincor2.partner_applications import (
        get_partner_store, reset_partner_store)
    url = f"sqlite:///{tmp_path}/partner_applications.db"
    assert get_partner_store(url) is not None
    try:
        resp = client.post("/api/partners/apply", json={
            "full_name": "Http Partner", "company": "Http Co",
            "email": "http@partner.example",
            "payout_email": "http@partner.example",
            "wallet_address": "0x2222222222222222222222222222222222222222",
            "terms_accepted": True, "payouts_opt_in": True,
            "sanctions_attested": True,
        })
        assert resp.status_code == 200
        pp = partner_env
        partner = pp.get_partner_by_email("http@partner.example")
        assert partner is not None
        assert partner["status"] == "applied"
        resp = client.post("/api/admin/partners/approve",
                           json={"partner_id": partner["partner_id"]},
                           headers=_admin_headers())
        assert resp.status_code == 200
        assert resp.get_json()["partner"]["status"] == "approved"
        # Statement view: wrong email is refused, right pair renders.
        resp = client.post("/partners/statement", data={
            "code": partner["code"], "email": "wrong@example.com"})
        assert b"No partner matches" in resp.data
        resp = client.post("/partners/statement", data={
            "code": partner["code"], "email": "http@partner.example"})
        assert resp.status_code == 200
        assert partner["code"].encode() in resp.data
    finally:
        reset_partner_store()


def test_rewards_retired(client):
    resp = client.get("/rewards")
    assert resp.status_code == 200
    body = resp.get_data(as_text=True)
    assert "retired" in body
    assert "/partners" in body
    assert client.post("/rewards/join", data={
        "email": "buyer@acme.io", "consent": "1"}).status_code == 410


def test_partners_page_has_no_earnings_claims(client):
    body = client.get("/partners").get_data(as_text=True)
    assert "10% partner share on tagged closes" in body
    assert "$3,500" in body and "$9,500" in body
    assert "$350" not in body
    assert "$950" not in body
    for field in ("payout_email", "wallet_address", "terms_accepted",
                  "payouts_opt_in", "sanctions_attested"):
        assert f'name="{field}"' in body


def test_rewards_credit_engine_retired(partner_env, tmp_path, monkeypatch):
    monkeypatch.setenv("SINCOR_DATA_DIR", str(tmp_path / "revdata"))
    from sincor2 import revenue_pipeline as rp
    ref, err = rp.create_referral("old@partner.example")
    assert not err and ref is not None
    out = rp.credit_engagement(ref["code"], 350_000)
    assert out["direct_cents"] == 0 and out["second_cents"] == 0
    assert rp.reward_policy()["second_pct"] == 0
    assert rp.reward_policy()["second_cap_cents"] == 0


# ---------------------------------------------------------------------------
# Oversight-review regression tests (Dec 27, 2026)
# ---------------------------------------------------------------------------

def _open_paypal_gate(pp, monkeypatch):
    fake = _FakePayPalClient()
    pp.set_paypal_client_factory(lambda: fake)
    monkeypatch.setenv("SINCOR_PAYPAL_PAYOUTS_APPROVED", "1")
    monkeypatch.setenv("PAYPAL_REST_API_ID", "cid")
    monkeypatch.setenv("PAYPAL_REST_API_SECRET", "secret")
    return fake


def test_rejected_partner_queued_payout_never_dispatches(partner_env,
                                                         monkeypatch):
    """Finding 1: rejection stops money already sitting in the queue."""
    pp = partner_env
    fake = _open_paypal_gate(pp, monkeypatch)
    partner = _approved(pp)  # no tax form yet -> payout will queue
    out = pp.on_sale_settled(rail="paypal", sale_ref="ORDER-40",
                             gross_cents=350_000,
                             partner_code=partner["code"],
                             buyer_email="buyer@acme.example")
    assert out["payout"]["queue_reason"] == "tax_form_missing"
    pp.reject_partner(partner["partner_id"], reason="fraud")
    pp.record_tax_form(partner["partner_id"])  # triggers dispatch attempt
    payout = pp.list_payouts(partner_id=partner["partner_id"])[0]
    assert payout["status"] == "queued"
    assert payout["queue_reason"] == "partner_not_approved:rejected"
    assert fake.calls == []


def test_suspend_blocks_dispatch_and_reinstate_is_explicit(partner_env,
                                                           monkeypatch):
    """Findings 1 + 10: suspension freezes payouts; re-approval of a
    suspended partner requires the explicit reinstate path."""
    pp = partner_env
    fake = _open_paypal_gate(pp, monkeypatch)
    partner = _approved(pp)
    pp.record_tax_form(partner["partner_id"])
    pp.suspend_partner(partner["partner_id"], reason="incident review")
    out = pp.on_sale_settled(rail="paypal", sale_ref="ORDER-41",
                             gross_cents=350_000,
                             partner_code=partner["code"],
                             buyer_email="buyer@acme.example")
    assert out["split"] is None  # no new splits while suspended
    assert pp.approve_partner(partner["partner_id"])["ok"] is False
    assert pp.approve_partner(partner["partner_id"],
                              reinstate=True)["ok"] is True
    assert fake.calls == []


def test_paypal_pending_batch_is_submitted_not_confirmed(partner_env,
                                                          monkeypatch):
    """Finding 4: batch creation is not payment; only a terminal
    SUCCESS poll confirms, and the balance is not credited before."""
    pp = partner_env
    fake = _FakePayPalClient(create_status="PENDING", poll_status="SUCCESS")
    pp.set_paypal_client_factory(lambda: fake)
    monkeypatch.setenv("SINCOR_PAYPAL_PAYOUTS_APPROVED", "1")
    monkeypatch.setenv("PAYPAL_REST_API_ID", "cid")
    monkeypatch.setenv("PAYPAL_REST_API_SECRET", "secret")
    partner = _approved(pp)
    pp.record_tax_form(partner["partner_id"])
    out = pp.on_sale_settled(rail="paypal", sale_ref="ORDER-42",
                             gross_cents=350_000,
                             partner_code=partner["code"],
                             buyer_email="buyer@acme.example")
    assert out["payout"]["status"] == "submitted"
    assert pp.partner_balance_cents(partner["partner_id"]) == 35_000
    refreshed = pp.refresh_payout(out["payout"]["payout_id"])
    assert refreshed["payout"]["status"] == "confirmed"
    assert pp.partner_balance_cents(partner["partner_id"]) == 0


def test_paypal_denied_batch_fails_and_can_redispatch(partner_env,
                                                      monkeypatch):
    """Findings 4 + 6: a denied batch fails the payout, and a failed
    payout can be re-dispatched (it is not stranded forever)."""
    pp = partner_env
    fake = _FakePayPalClient(create_status="PENDING", poll_status="DENIED")
    pp.set_paypal_client_factory(lambda: fake)
    monkeypatch.setenv("SINCOR_PAYPAL_PAYOUTS_APPROVED", "1")
    monkeypatch.setenv("PAYPAL_REST_API_ID", "cid")
    monkeypatch.setenv("PAYPAL_REST_API_SECRET", "secret")
    partner = _approved(pp)
    pp.record_tax_form(partner["partner_id"])
    out = pp.on_sale_settled(rail="paypal", sale_ref="ORDER-43",
                             gross_cents=350_000,
                             partner_code=partner["code"],
                             buyer_email="buyer@acme.example")
    payout_id = out["payout"]["payout_id"]
    assert pp.refresh_payout(payout_id)["payout"]["status"] == "failed"
    fake.create_status = "SUCCESS"
    again = pp.dispatch_payout(payout_id)
    assert again["payout"]["status"] == "confirmed"
    assert len(fake.calls) == 2


def test_transient_dispatch_error_can_be_retried(partner_env, monkeypatch):
    """Finding 6: a transient rail error marks the payout failed, and
    the next dispatch attempt retries instead of wedging."""
    pp = partner_env
    fake = _open_paypal_gate(pp, monkeypatch)
    partner = _approved(pp)
    pp.record_tax_form(partner["partner_id"])
    fake.raise_on_create = True
    out = pp.on_sale_settled(rail="paypal", sale_ref="ORDER-44",
                             gross_cents=350_000,
                             partner_code=partner["code"],
                             buyer_email="buyer@acme.example")
    assert out["payout"]["status"] == "failed"
    fake.raise_on_create = False
    again = pp.dispatch_payout(out["payout"]["payout_id"])
    assert again["payout"]["status"] == "confirmed"
    assert len(fake.calls) == 1


def test_duplicate_split_event_cannot_inflate_balance(partner_env):
    """Finding 3 (defense in depth): even a hand-forged duplicate
    split_computed event cannot raise the balance that gates payouts,
    and reconcile() flags it."""
    pp = partner_env
    from sincor2 import partner_ledger
    partner = _approved(pp)
    pp.record_tax_form(partner["partner_id"])
    pp.on_sale_settled(rail="paypal", sale_ref="ORDER-45",
                       gross_cents=350_000, partner_code=partner["code"],
                       buyer_email="buyer@acme.example")
    assert pp.partner_balance_cents(partner["partner_id"]) == 35_000
    partner_ledger.append_event(
        "split_computed", partner_id=partner["partner_id"],
        sale_ref="ORDER-45",
        payload={"rail": "paypal", "gross_cents": 350_000,
                 "partner_share_cents": 35_000,
                 "sincor_share_cents": 315_000, "share_pct": 10})
    assert pp.partner_balance_cents(partner["partner_id"]) == 35_000
    issues = [d["issue"] for d in pp.reconcile()["discrepancies"]]
    assert "duplicate_split_events" in issues


def test_tail_truncation_breaks_chain_verification(partner_env):
    """Finding 5: deleting the newest ledger event is detected via the
    external anchor (count + head hash stored beside the database)."""
    pp = partner_env
    from sincor2 import partner_ledger
    _approved(pp)
    assert partner_ledger.verify_chain() is True
    db = partner_ledger.ledger_db_path()
    conn = sqlite3.connect(str(db))
    try:
        conn.execute("DROP TRIGGER partner_events_no_delete")
        conn.execute(
            "DELETE FROM partner_events WHERE seq ="
            " (SELECT MAX(seq) FROM partner_events)")
        conn.commit()
    finally:
        conn.close()
    assert partner_ledger.verify_chain() is False


def test_self_referral_via_payout_email_and_wallet(partner_env):
    """Finding 8: self-referral is blocked on the payout email and on
    the payer wallet, not just the account email."""
    pp = partner_env
    partner = _approved(
        pp, email="owner@partner.example",
        payout_email="cashout@partner.example")
    out = pp.on_sale_settled(rail="paypal", sale_ref="ORDER-46",
                             gross_cents=350_000,
                             partner_code=partner["code"],
                             buyer_email="cashout@partner.example")
    assert out["split"] is None
    assert out["reason"] == "self_referral_blocked"
    out = pp.on_sale_settled(
        rail="x402", sale_ref="CHAL-46", gross_cents=350_000,
        partner_code=partner["code"], buyer_email="someone@else.example",
        payer_wallet="0x1111111111111111111111111111111111111111")
    assert out["split"] is None
    assert out["reason"] == "self_referral_blocked"
    assert pp.list_payouts() == []

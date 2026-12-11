"""Outside review (2026-12-10) MP-13 (LIVE): /api/platform/verify had
a check-then-act race — two drives of the same finalized checkout
both reached activate_subscription() before either marked the
checkout fulfilled, and each call extended the subscription by
another 30 days. One payment could buy many months.

The route must use activate_subscription_idempotent (journaled per
payment_id, BEGIN IMMEDIATE), like the rail path already does. This
test drives the same finalized monthly checkout through the real
route twice and asserts the subscription period advances exactly
once. It fails on the pre-fix route (period_end moves twice).
"""
from __future__ import annotations

import pytest

TX_A = "0x" + "aa" * 32
PAYER = "0x" + "11" * 20


@pytest.fixture()
def mvp_env(tmp_path, monkeypatch):
    import sincor2.mvp_app as mvp
    import sincor2.mvp_blueprints.billing as billing
    import sincor2.platform_payments as pp

    monkeypatch.setattr(mvp, "DB_PATH", str(tmp_path / "orders.db"))
    mvp.init_db()
    guides = tmp_path / "guides"
    guides.mkdir()
    monkeypatch.setattr(billing, "pdf_guides_dir", str(guides))
    monkeypatch.setenv("ORDERS_DB_PATH", str(tmp_path / "platform.db"))
    pp.init_platform_payments_db()
    mvp.app.config.update(TESTING=True)
    monkeypatch.setattr(billing, "trigger_fulfillment", lambda *a, **k: None)
    return mvp.app.test_client(), billing, mvp


def _finalized_payload():
    return {
        "ok": True,
        "status": "finalized",
        "payment_id": "PLAT-IDEM-1",
        "order_id": "TOKEN-ORD-PLAT-IDEM-1",
        "tx_hash": TX_A,
        "payer_wallet": PAYER,
        "product_name": "Professional",
        "plan_id": "intel",
        "token": "AXM",
        "amount_atomic": str(10**18),
        "amount_display": 1.0,
        "usd_reference": 149.0,
        "order_type": "subscription",
        "billing": "month",
        "customer_email": "buyer@test.com",
        "confirmations": 12,
        "required_confirmations": 12,
        "ofac_verdict": "pass",
    }


def test_plain_activation_is_journaled_against_later_redrive(mvp_env):
    # Independent re-review B (2026-12-10) MEDIUM: a payment activated
    # through the plain activate_subscription() path was never
    # journaled; once a later purchase overwrote the row's single
    # last_payment_id slot, an idempotent re-drive of the old payment
    # missed both the journal and the legacy fallback and extended
    # the subscription a second time. The plain path must journal in
    # its own transaction so any later re-drive is recognized.
    import sincor2.platform_payments as pp

    kw = dict(
        wallet=PAYER,
        plan_id="intel",
        product_name="Professional",
        token="AXM",
        tx_hash=TX_A,
        email="buyer@test.com",
    )
    first = pp.activate_subscription(payment_id="P-OLD", **kw)
    pp.activate_subscription(payment_id="P-NEW", **kw)
    end_after_two_payments = _period_end()
    assert end_after_two_payments != first["period_end"]

    again = pp.activate_subscription_idempotent(payment_id="P-OLD", **kw)
    assert again.get("already_applied") is True, again
    assert _period_end() == end_after_two_payments


def test_blank_payment_id_rejected_by_both_entry_points(mvp_env):
    # Loop re-review LOW-1 (2026-12-11): the journal keys on
    # payment_id TEXT PRIMARY KEY — "" creates one global poison row
    # (a second wallet's "" call returned the FIRST wallet's
    # subscription), and None is never deduped (SQLite treats NULLs
    # as distinct). Both entry points must fail fast, creating
    # nothing. Fails on the pre-fix code (no validation).
    import sincor2.platform_payments as pp

    kw = dict(
        wallet=PAYER,
        plan_id="intel",
        product_name="Professional",
        token="AXM",
        tx_hash=TX_A,
        email="buyer@test.com",
    )
    for bad_id in ("", "   ", None):
        for fn in (pp.activate_subscription, pp.activate_subscription_idempotent):
            with pytest.raises(ValueError):
                fn(payment_id=bad_id, **kw)
    assert pp.list_subscriptions(PAYER) == []


def test_plain_redrive_same_payment_does_not_extend(mvp_env):
    # Loop re-review LOW-2 (2026-12-11): the plain path journaled
    # its activation but never CHECKED the journal, so a plain ->
    # plain re-drive of one payment extended twice. Fails on the
    # pre-fix code (period_end advances on the second call).
    import sincor2.platform_payments as pp

    kw = dict(
        wallet=PAYER,
        plan_id="intel",
        product_name="Professional",
        token="AXM",
        tx_hash=TX_A,
        email="buyer@test.com",
    )
    first = pp.activate_subscription(payment_id="PLAIN-1", **kw)
    again = pp.activate_subscription(payment_id="PLAIN-1", **kw)
    assert again.get("already_applied") is True, again
    assert again["period_end"] == first["period_end"]
    assert _period_end() == first["period_end"]


def _period_end():
    import sincor2.platform_payments as pp

    subs = pp.list_subscriptions(PAYER)
    assert subs, "subscription should exist after first drive"
    return subs[0]["period_end"]


def test_same_payment_driven_twice_extends_once(mvp_env, monkeypatch):
    client, billing, mvp = mvp_env
    payload = _finalized_payload()
    monkeypatch.setattr(
        billing, "platform_verify_checkout", lambda *a, **k: dict(payload)
    )

    r1 = client.post(
        "/api/platform/verify", json={"payment_id": "PLAT-IDEM-1", "tx_hash": TX_A}
    )
    assert r1.status_code == 200, r1.data
    end_after_first = _period_end()

    # Second drive of the SAME payment (the race / re-drive window):
    # the verifier still reports 'finalized' because the fulfilled
    # mark has not landed yet.
    r2 = client.post(
        "/api/platform/verify", json={"payment_id": "PLAT-IDEM-1", "tx_hash": TX_A}
    )
    assert r2.status_code == 200, r2.data
    end_after_second = _period_end()

    assert end_after_second == end_after_first, (
        f"one payment extended twice: {end_after_first} -> {end_after_second}"
    )

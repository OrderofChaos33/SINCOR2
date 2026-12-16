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


# --- Loop re-check 2026-12-13: Seat 1 + Seat 2 LOW findings ---

OTHER = "0x" + "22" * 20


def _kw(wallet=PAYER):
    return dict(
        wallet=wallet,
        plan_id="intel",
        product_name="Professional",
        token="AXM",
        tx_hash=TX_A,
        email="buyer@test.com",
    )


def test_padded_payment_id_redrive_dedupes(mvp_env):
    # Seat 2 LOW-1: _require_payment_id stripped only to REJECT
    # blanks; the raw padded string became the journal key, so
    # "PAY-9 " was a different payment from "PAY-9" and extended a
    # second (and a third) time. The normalized (stripped) ID must
    # key the journal in both entry points. Fails on pre-fix code.
    import sincor2.platform_payments as pp

    first = pp.activate_subscription_idempotent(payment_id="PAY-9", **_kw())
    padded = pp.activate_subscription_idempotent(payment_id="  PAY-9  ", **_kw())
    assert padded.get("already_applied") is True, padded
    assert padded["period_end"] == first["period_end"]
    padded_plain = pp.activate_subscription(payment_id=" PAY-9", **_kw())
    assert padded_plain.get("already_applied") is True, padded_plain
    assert _period_end() == first["period_end"]


def test_journal_hit_under_other_wallet_refused(mvp_env):
    # Seat 1/Seat 2 LOW-2: on a journal hit both entry points
    # returned the ORIGINAL payer's wallet/subscription_id/
    # period_end to any caller presenting the payment_id, with no
    # wallet/plan binding check. A re-drive under a different
    # wallet must be refused and must create nothing for it.
    # Fails on pre-fix code (returns wallet A's data to wallet B).
    import sincor2.platform_payments as pp

    first = pp.activate_subscription_idempotent(payment_id="PAY-X", **_kw())
    for fn in (pp.activate_subscription, pp.activate_subscription_idempotent):
        with pytest.raises(ValueError):
            fn(payment_id="PAY-X", **_kw(wallet=OTHER))
    assert pp.list_subscriptions(OTHER) == []
    assert _period_end() == first["period_end"]


def test_plain_legacy_last_payment_id_redrive_dedupes(mvp_env):
    # Seat 1 LOW-3: the idempotent path freezes a pre-journal
    # (legacy) activation found via last_payment_id into the
    # journal; the plain path had no such check, so a legacy
    # activation re-driven through plain extended a second time.
    # Fails on pre-fix code (period_end advances).
    import sincor2.platform_payments as pp
    from datetime import datetime, timedelta, timezone

    now = datetime.now(timezone.utc)
    legacy_end = (now + timedelta(days=30)).isoformat()
    with pp._conn() as conn:
        conn.execute(
            """INSERT INTO platform_subscriptions
               (id, wallet, email, plan_id, product_name, token, status,
                period_start, period_end, last_tx_hash, last_payment_id,
                created_at, updated_at)
               VALUES (?, ?, ?, ?, ?, ?, 'active', ?, ?, ?, ?, ?, ?)""",
            ("sub_legacy1", PAYER.lower(), "buyer@test.com", "intel",
             "Professional", "AXM", now.isoformat(), legacy_end, TX_A,
             "LEGACY-1", now.isoformat(), now.isoformat()),
        )
        conn.commit()

    again = pp.activate_subscription(payment_id="LEGACY-1", **_kw())
    assert again.get("already_applied") is True, again
    assert again["period_end"] == legacy_end
    assert _period_end() == legacy_end


def test_journal_hit_reports_current_status(mvp_env):
    # Seat 1 INFO-2: the journal-hit result hardcoded
    # "status": "active" even when the subscription had since
    # been cancelled. The re-drive must report the row's current
    # status. Fails on pre-fix code (returns "active").
    import sincor2.platform_payments as pp

    first = pp.activate_subscription_idempotent(payment_id="PAY-S", **_kw())
    with pp._conn() as conn:
        conn.execute(
            "UPDATE platform_subscriptions SET status='cancelled' WHERE id=?",
            (first["subscription_id"],),
        )
        conn.commit()
    again = pp.activate_subscription_idempotent(payment_id="PAY-S", **_kw())
    assert again.get("already_applied") is True, again
    assert again["status"] == "cancelled", again


def test_plain_concurrent_redrive_extends_once(mvp_env):
    # Seat 1 LOW-1: the plain path checked/inserted the journal
    # inside a DEFERRED transaction (no BEGIN IMMEDIATE), unlike
    # the idempotent path — two concurrent plain calls could both
    # miss the journal SELECT and both extend. 16 barrier-started
    # threads on one payment_id must yield exactly one extension.
    import sincor2.platform_payments as pp
    from concurrent.futures import ThreadPoolExecutor
    import threading

    barrier = threading.Barrier(16)

    def drive(_):
        barrier.wait(timeout=30)
        return pp.activate_subscription(payment_id="PAY-C", **_kw())

    with ThreadPoolExecutor(max_workers=16) as ex:
        results = list(ex.map(drive, range(16)))
    applied = [r for r in results if not r.get("already_applied")]
    assert len(applied) == 1, results
    assert _period_end() == applied[0]["period_end"]


def test_route_binding_mismatch_is_409_not_500(mvp_env, monkeypatch):
    # Loop re-check 2026-12-13 Seat 3 F1: the journal binding check
    # raises ValueError inside activate_subscription_idempotent;
    # the /api/platform/verify route called it unguarded, so a
    # journal/checkout divergence (payment_id journaled under a
    # different wallet) escaped as HTTP 500. The route must answer
    # 409 and leave the checkout un-fulfilled for a corrected
    # retry. Fails on the unguarded route (500).
    import sincor2.platform_payments as pp

    client, billing, mvp = mvp_env
    payload = _finalized_payload()
    monkeypatch.setattr(
        billing, "platform_verify_checkout", lambda *a, **k: dict(payload)
    )
    # Journal PLAT-IDEM-1 under a DIFFERENT wallet first (e.g. the
    # payment was activated through another entry point).
    pp.activate_subscription_idempotent(
        payment_id="PLAT-IDEM-1", **_kw(wallet=OTHER)
    )
    r = client.post(
        "/api/platform/verify", json={"payment_id": "PLAT-IDEM-1", "tx_hash": TX_A}
    )
    assert r.status_code == 409, (r.status_code, r.data)
    assert pp.list_subscriptions(PAYER) == []


def test_route_refused_activation_fires_no_fulfillment(mvp_env, monkeypatch):
    # Loop re-check 2026-12-14 Seat 2 LOW-2 + Seat 3 adjudication:
    # the route promoted the orders row and called
    # trigger_fulfillment BEFORE the activation call, so a
    # binding-mismatch drive answered 409 yet had already fired
    # fulfillment — and the corrected retry fired it AGAIN. The
    # effect boundary's idempotency key does not save this:
    # check_money_effect maps a duplicate dispatch back to
    # (True, ...) and the delivery body (thank-you email at
    # billing.py's send_thank_you_email) re-executes. Activation
    # must run first: a refused drive dispatches zero fulfillment,
    # and the corrected retry dispatches it exactly once. Fails
    # on pre-fix code (fulfillment count is 1 after the 409).
    import sincor2.platform_payments as pp

    client, billing, mvp = mvp_env
    calls = []
    monkeypatch.setattr(
        billing, "trigger_fulfillment",
        lambda *a, **k: calls.append(a[0] if a else None),
    )
    payload = _finalized_payload()
    monkeypatch.setattr(
        billing, "platform_verify_checkout", lambda *a, **k: dict(payload)
    )
    # Journal PLAT-IDEM-1 under a DIFFERENT wallet first.
    pp.activate_subscription_idempotent(
        payment_id="PLAT-IDEM-1", **_kw(wallet=OTHER)
    )
    r = client.post(
        "/api/platform/verify", json={"payment_id": "PLAT-IDEM-1", "tx_hash": TX_A}
    )
    assert r.status_code == 409, (r.status_code, r.data)
    assert calls == [], calls

    # Corrected retry: the same payment presented by its true payer.
    payload["payer_wallet"] = OTHER
    r2 = client.post(
        "/api/platform/verify", json={"payment_id": "PLAT-IDEM-1", "tx_hash": TX_A}
    )
    assert r2.status_code == 200, (r2.status_code, r2.data)
    assert len(calls) == 1, calls


def test_legacy_payment_under_other_wallet_refused(mvp_env):
    # Loop re-check 2026-12-13 ~17:09 Seat 2 LOW-1: the legacy
    # fallback lookup is scoped to the caller's own wallet+plan,
    # and a pre-journal payment has no journal row binding it —
    # so a re-drive of wallet A's legacy payment under wallet B
    # created a subscription for B, journaled the payment bound
    # to B, and locked A out with a binding mismatch. Both entry
    # points must refuse a payment_id any existing row already
    # bears under a different wallet or plan, create nothing, and
    # leave the true payer's own re-drive working. Fails on
    # pre-fix code (wallet B gets a subscription).
    import sincor2.platform_payments as pp
    from datetime import datetime, timedelta, timezone

    now = datetime.now(timezone.utc)
    legacy_end = (now + timedelta(days=30)).isoformat()
    with pp._conn() as conn:
        conn.execute(
            """INSERT INTO platform_subscriptions
               (id, wallet, email, plan_id, product_name, token, status,
                period_start, period_end, last_tx_hash, last_payment_id,
                created_at, updated_at)
               VALUES (?, ?, ?, ?, ?, ?, 'active', ?, ?, ?, ?, ?, ?)""",
            ("sub_legacy2", PAYER.lower(), "buyer@test.com", "intel",
             "Professional", "AXM", now.isoformat(), legacy_end, TX_A,
             "LEGACY-2", now.isoformat(), now.isoformat()),
        )
        conn.commit()

    for fn in (pp.activate_subscription, pp.activate_subscription_idempotent):
        with pytest.raises(ValueError):
            fn(payment_id="LEGACY-2", **_kw(wallet=OTHER))
    assert pp.list_subscriptions(OTHER) == []
    with pp._conn() as conn:
        journal_rows = conn.execute(
            "SELECT COUNT(*) AS n FROM platform_activation_journal "
            "WHERE payment_id='LEGACY-2'"
        ).fetchone()["n"]
    assert journal_rows == 0

    # The true payer's own re-drive still dedupes, unharmed.
    again = pp.activate_subscription_idempotent(payment_id="LEGACY-2", **_kw())
    assert again.get("already_applied") is True, again
    assert again["period_end"] == legacy_end
    assert _period_end() == legacy_end


def test_invisible_char_payment_id_rejected(mvp_env):
    # Loop re-check 2026-12-13 ~20:09 Seats 1+2 LOW: _require_payment_id
    # normalized with str.strip() only, which does not remove
    # zero-width/control characters — a ZWSP-suffixed re-drive of an
    # applied payment keyed to a different journal row and extended a
    # second time, and an all-ZWSP "blank-equivalent" ID was accepted
    # and created a subscription. Both entry points must reject any
    # payment_id carrying a Cc/Cf character and create nothing.
    # Fails on pre-fix code (ZWSP re-drive extends; ZWSP-only creates).
    import sincor2.platform_payments as pp

    first = pp.activate_subscription_idempotent(payment_id="PAY-Z", **_kw())
    for bad in ("PAY-Z\u200b", "\u200bPAY-Z", "PAY-Z\x00", "\u200b", "\u200d"):
        for fn in (pp.activate_subscription, pp.activate_subscription_idempotent):
            with pytest.raises(ValueError):
                fn(payment_id=bad, **_kw())
    subs = pp.list_subscriptions(PAYER)
    assert len(subs) == 1
    assert _period_end() == first["period_end"]


def test_combining_mark_payment_id_rejected_and_nfc_dedupes(mvp_env):
    # Loop re-check 2026-12-13 ~23:09 Seat 2 LOW-1: _require_payment_id
    # rejected only Cc/Cf, so a combining-mark variant (category Mn)
    # of an applied payment_id keyed to a DIFFERENT journal row and
    # extended a second time, and canonically equivalent NFC/NFD
    # spellings keyed differently. Both entry points must reject any
    # payment_id carrying a combining mark (Mn/Mc/Me), and NFC/NFD
    # spellings of the same ID must dedupe to one application.
    # Fails on pre-fix code (mark variant extends; NFD re-drive extends).
    import sincor2.platform_payments as pp

    first = pp.activate_subscription_idempotent(payment_id="PAY-1", **_kw())
    # Note: the mark variants hang off "1" — a base character with no
    # precomposed form, so the marks survive NFC and must be rejected
    # (a mark that composes away, e.g. M + U+0301 -> Ḿ, instead keys
    # canonically, which is the NFC dedupe case covered below).
    for bad in ("PAY-1\u0301", "PAY-1\ufe0f", "PAY-1\u093e", "\u0301"):
        for fn in (pp.activate_subscription, pp.activate_subscription_idempotent):
            with pytest.raises(ValueError):
                fn(payment_id=bad, **_kw())
    subs = pp.list_subscriptions(PAYER)
    assert len(subs) == 1
    assert _period_end() == first["period_end"]

    # Canonical equivalence: NFC "PAY-é1" applied once; its NFD
    # spelling (e + U+0301) NFC-normalizes to the same ID (the mark
    # composes into é and disappears), so the re-drive must dedupe
    # as already_applied, never extend a second time.
    nfc_first = pp.activate_subscription_idempotent(
        payment_id="PAY-\u00e91", **_kw()
    )
    assert not nfc_first.get("already_applied")
    nfd_redrive = pp.activate_subscription_idempotent(
        payment_id="PAY-e\u03011", **_kw()
    )
    assert nfd_redrive.get("already_applied")
    assert _period_end() == nfc_first["period_end"]


def test_legacy_cancelled_payment_redrive_does_not_resurrect(mvp_env):
    # Loop re-check 2026-12-13 ~20:09 Seat 1 LOW-2: the legacy
    # fallback only matched status='active' rows, so a pre-journal
    # payment whose row was cancelled before journaling fell through
    # and was applied again as a brand-new active subscription.
    # Both entry points must return the consumed payment as
    # already_applied with its CURRENT (cancelled) status and create
    # nothing. Fails on pre-fix code (a new active sub appears).
    import sincor2.platform_payments as pp
    from datetime import datetime, timedelta, timezone

    now = datetime.now(timezone.utc)
    legacy_end = (now + timedelta(days=30)).isoformat()
    with pp._conn() as conn:
        conn.execute(
            """INSERT INTO platform_subscriptions
               (id, wallet, email, plan_id, product_name, token, status,
                period_start, period_end, last_tx_hash, last_payment_id,
                created_at, updated_at)
               VALUES (?, ?, ?, ?, ?, ?, 'cancelled', ?, ?, ?, ?, ?, ?)""",
            ("sub_legacy3", PAYER.lower(), "buyer@test.com", "intel",
             "Professional", "AXM", now.isoformat(), legacy_end, TX_A,
             "LEGACY-3", now.isoformat(), now.isoformat()),
        )
        conn.commit()

    for fn in (pp.activate_subscription, pp.activate_subscription_idempotent):
        again = fn(payment_id="LEGACY-3", **_kw())
        assert again.get("already_applied") is True, again
        assert again["status"] == "cancelled", again
        assert again["subscription_id"] == "sub_legacy3", again
        assert again["period_end"] == legacy_end, again
    subs = pp.list_subscriptions(PAYER)
    assert [s["id"] for s in subs] == ["sub_legacy3"]
    assert subs[0]["status"] == "cancelled"


def test_legacy_active_payment_with_duplicate_active_rows_dedupes(mvp_env):
    # Loop re-check 2026-12-14 Seat 2 LOW-1: the legacy-active
    # fallback matched the payment only against the single active
    # row an unordered fetchone returned for (wallet, plan). With
    # duplicate active rows for one wallet+plan (legacy-era data),
    # the payment's own row was not necessarily that row, so a
    # re-drive fell through and extended the OTHER row — one
    # payment, a second extension. Both entry points must find the
    # payment by last_payment_id across all active rows, return
    # already_applied for ITS row, and extend nothing. Fails on
    # pre-fix code (row A advances another 30 days).
    import sincor2.platform_payments as pp
    from datetime import datetime, timedelta, timezone

    first = pp.activate_subscription_idempotent(
        payment_id="P-NEW", **_kw())
    end_a = first["period_end"]

    now = datetime.now(timezone.utc)
    legacy_end = (now + timedelta(days=30)).isoformat()
    with pp._conn() as conn:
        conn.execute(
            """INSERT INTO platform_subscriptions
               (id, wallet, email, plan_id, product_name, token, status,
                period_start, period_end, last_tx_hash, last_payment_id,
                created_at, updated_at)
               VALUES (?, ?, ?, ?, ?, ?, 'active', ?, ?, ?, ?, ?, ?)""",
            ("sub_dup_legacy", PAYER.lower(), "buyer@test.com", "intel",
             "Professional", "AXM", now.isoformat(), legacy_end, TX_A,
             "P-OLD", now.isoformat(), now.isoformat()),
        )
        conn.commit()

    for fn in (pp.activate_subscription_idempotent,
               pp.activate_subscription):
        again = fn(payment_id="P-OLD", **_kw())
        assert again.get("already_applied") is True, again
        assert again["subscription_id"] == "sub_dup_legacy", again
        assert again["period_end"] == legacy_end, again
    subs = {s["id"]: s for s in pp.list_subscriptions(PAYER)}
    assert subs[first["subscription_id"]]["period_end"] == end_a
    assert subs["sub_dup_legacy"]["period_end"] == legacy_end


# --- Loop re-check 2026-12-14 ~07:09: Seat 1 + Seat 2 LOW findings ---

def test_interior_line_separator_payment_id_rejected(mvp_env):
    # Seat 2 LOW-1: Zl/Zp (U+2028/U+2029) were not in the rejected
    # category set and strip() only removes them at the edges, so an
    # interior variant keyed a NEW journal row and extended again.
    import sincor2.platform_payments as pp
    pp.activate_subscription_idempotent(payment_id="PAY-1", **_kw())
    end = _period_end()
    for bad in ("PAY 1", "PAY 1"):
        for fn in (pp.activate_subscription, pp.activate_subscription_idempotent):
            with pytest.raises(ValueError):
                fn(payment_id=bad, **_kw())
    assert _period_end() == end


def test_journal_hit_with_deleted_row_fails_closed(mvp_env):
    # Seat 1 LOW-1: _journal_hit_result fell back to status "active"
    # when the journaled subscription row no longer existed.
    import sincor2.platform_payments as pp
    first = pp.activate_subscription_idempotent(payment_id="P-DEL", **_kw())
    with pp._conn() as conn:
        conn.execute("DELETE FROM platform_subscriptions WHERE id=?",
                     (first["subscription_id"],))
        conn.commit()
    for fn in (pp.activate_subscription, pp.activate_subscription_idempotent):
        with pytest.raises(ValueError):
            fn(payment_id="P-DEL", **_kw())


def test_route_redrive_fires_fulfillment_once(mvp_env, monkeypatch):
    # Seat 2 LOW-2: a finalized re-drive deduped the activation but
    # still dispatched trigger_fulfillment a second time.
    client, billing, mvp = mvp_env
    calls = []
    monkeypatch.setattr(billing, "trigger_fulfillment",
                        lambda *a, **k: calls.append(1))
    payload = _finalized_payload()
    monkeypatch.setattr(billing, "platform_verify_checkout",
                        lambda *a, **k: dict(payload))
    for _ in range(2):
        r = client.post("/api/platform/verify",
                        json={"payment_id": "PLAT-IDEM-1", "tx_hash": TX_A})
        assert r.status_code == 200, (r.status_code, r.data)
    assert calls == [1], calls


def test_route_verifier_exception_leaks_no_detail(mvp_env, monkeypatch):
    # Seat 2 LOW-3: verifier exception text was returned verbatim.
    client, billing, mvp = mvp_env
    def _boom(*a, **k):
        raise RuntimeError("INTERNAL_SECRET_XYZ /srv/private/path")
    monkeypatch.setattr(billing, "platform_verify_checkout", _boom)
    r = client.post("/api/platform/verify",
                    json={"payment_id": "PLAT-IDEM-1", "tx_hash": TX_A})
    assert r.status_code == 402, (r.status_code, r.data)
    assert b"INTERNAL_SECRET_XYZ" not in r.data
    assert b"/srv/private" not in r.data


def test_route_activation_runtime_error_is_not_500(mvp_env, monkeypatch):
    # Seat 2 LOW-5: only ValueError was caught around activation;
    # other exceptions escaped as HTTP 500.
    client, billing, mvp = mvp_env
    payload = _finalized_payload()
    monkeypatch.setattr(billing, "platform_verify_checkout",
                        lambda *a, **k: dict(payload))
    def _boom(**k):
        raise RuntimeError("db locked internally")
    monkeypatch.setattr(billing, "activate_subscription_idempotent", _boom)
    r = client.post("/api/platform/verify",
                    json={"payment_id": "PLAT-IDEM-1", "tx_hash": TX_A})
    assert r.status_code == 503, (r.status_code, r.data)
    assert b"db locked" not in r.data


def test_legacy_checksum_case_wallet_dedupes_for_true_payer(mvp_env):
    # Seat 2 LOW-4: a legacy row stored with a checksum-case wallet
    # permanently locked out its true payer (case-sensitive compare).
    import sincor2.platform_payments as pp
    from datetime import datetime, timedelta, timezone
    mixed = "0x" + "aB" * 20
    now = datetime.now(timezone.utc)
    legacy_end = (now + timedelta(days=30)).isoformat()
    with pp._conn() as conn:
        conn.execute(
            """INSERT INTO platform_subscriptions
               (id, wallet, email, plan_id, product_name, token, status,
                period_start, period_end, last_tx_hash, last_payment_id,
                created_at, updated_at)
               VALUES (?, ?, ?, ?, ?, ?, 'active', ?, ?, ?, ?, ?, ?)""",
            ("sub_checksum", mixed, "buyer@test.com", "intel",
             "Professional", "AXM", now.isoformat(), legacy_end, TX_A,
             "LEGACY-CASE", now.isoformat(), now.isoformat()),
        )
        conn.commit()
    again = pp.activate_subscription_idempotent(
        payment_id="LEGACY-CASE", **_kw(wallet=mixed))
    assert again.get("already_applied") is True, again
    assert again["subscription_id"] == "sub_checksum", again
    assert again["period_end"] == legacy_end, again


def test_invisible_space_separator_payment_id_rejected(mvp_env):
    # Seat 3 LOW-1 (2026-12-14): invisible Zs separators (NBSP,
    # narrow NBSP, figure space, ideographic space) keyed new
    # journal rows and extended again. Fails on bbddfd49b.
    import sincor2.platform_payments as pp
    pp.activate_subscription_idempotent(payment_id="PAY-1", **_kw())
    end = _period_end()
    for bad in ("PAY 1", "PAY 1", "PAY 1", "PAY　1"):
        for fn in (pp.activate_subscription, pp.activate_subscription_idempotent):
            with pytest.raises(ValueError):
                fn(payment_id=bad, **_kw())
    assert _period_end() == end


def test_route_fulfillment_raise_is_retryable(mvp_env, monkeypatch):
    # Seat 3 LOW-2 (2026-12-14): if the first trigger_fulfillment
    # dispatch raises, the completed order row made the exactly-once
    # gate suppress every re-drive — fulfillment lost behind a 200.
    # The route must answer 503, roll the order back, and dispatch
    # exactly once on the re-drive. Fails on bbddfd49b.
    client, billing, mvp = mvp_env
    calls = []
    state = {"fail": True}
    def _flaky(*a, **k):
        if state["fail"]:
            raise RuntimeError("dispatch boom")
        calls.append(1)
    monkeypatch.setattr(billing, "trigger_fulfillment", _flaky)
    payload = _finalized_payload()
    monkeypatch.setattr(billing, "platform_verify_checkout",
                        lambda *a, **k: dict(payload))
    r = client.post("/api/platform/verify",
                    json={"payment_id": "PLAT-IDEM-1", "tx_hash": TX_A})
    assert r.status_code == 503, (r.status_code, r.data)
    state["fail"] = False
    r2 = client.post("/api/platform/verify",
                     json={"payment_id": "PLAT-IDEM-1", "tx_hash": TX_A})
    assert r2.status_code == 200, (r2.status_code, r2.data)
    assert calls == [1], calls


def test_nfkc_compatibility_payment_id_redrive_dedupes(mvp_env):
    # Loop re-check 2026-12-14 ~14:09 Seat 1 LOW: _require_payment_id
    # canonicalized with NFC only, so an NFKC compatibility spelling
    # (fullwidth) of an applied payment_id keyed a DISTINCT journal
    # row and extended a second time. Compatibility spellings must
    # fold to the same journal key and dedupe as already_applied.
    # Fails on pre-fix code (fullwidth re-drive extends again).
    import sincor2.platform_payments as pp

    first = pp.activate_subscription_idempotent(payment_id="PAY-1", **_kw())
    assert not first.get("already_applied")
    for variant in ("ＰＡＹ-１", "PAY-①", "ⓅAY-1"):
        again = pp.activate_subscription_idempotent(payment_id=variant, **_kw())
        assert again.get("already_applied") is True, (variant, again)
        assert again["period_end"] == first["period_end"], variant
    assert _period_end() == first["period_end"]
    subs = pp.list_subscriptions(PAYER)
    assert len(subs) == 1


def test_invisible_filler_payment_id_rejected(mvp_env):
    # Loop re-check 2026-12-14 ~14:09 Seat 2 LOW-1: blank-rendering
    # filler characters in categories Lo/So (Hangul fillers, Braille
    # blank, object replacement) were in no rejected category and
    # not in the invisible-Zs set, so each keyed a new journal row
    # and extended again. Both entry points must reject them and
    # create nothing. Fails on pre-fix code (filler variants extend).
    import sincor2.platform_payments as pp

    first = pp.activate_subscription_idempotent(payment_id="PAY-F", **_kw())
    for bad in ("PAY-F\u115f", "PAY-F\u1160", "PAY-F\u3164", "PAY-F\uffa0",
                "PAY-F\u2800", "PAY-F\ufffc", "\u115f", "\u2800"):
        for fn in (pp.activate_subscription, pp.activate_subscription_idempotent):
            with pytest.raises(ValueError):
                fn(payment_id=bad, **_kw())
    subs = pp.list_subscriptions(PAYER)
    assert len(subs) == 1
    assert _period_end() == first["period_end"]


def test_noglyph_category_payment_id_rejected(mvp_env):
    # Loop re-check 2026-12-14 ~14:17 Seat 3 LOW: no-glyph characters
    # in categories Cn (unassigned / noncharacters), Co (private use)
    # and Cs (lone surrogates) were in no rejected category, so a
    # Cn/Co variant of an applied payment_id keyed a new journal row
    # and extended a second time, and a lone-surrogate ID passed
    # validation then crashed the journal lookup with an unhandled
    # UnicodeEncodeError instead of a clean ValueError. Both entry
    # points must reject all three categories and create nothing.
    # Fails on pre-fix code (Cn/Co variants extend; surrogate raises
    # UnicodeEncodeError, not ValueError).
    import sincor2.platform_payments as pp

    first = pp.activate_subscription_idempotent(payment_id="PAY-1", **_kw())
    for bad in ("PAY-1\ufffe", "PAY-1\u0378", "PAY-1\ue000",
                "PAY-\ud800-1", "\ue000", "\ufffe"):
        for fn in (pp.activate_subscription, pp.activate_subscription_idempotent):
            with pytest.raises(ValueError):
                fn(payment_id=bad, **_kw())
    subs = pp.list_subscriptions(PAYER)
    assert len(subs) == 1
    assert _period_end() == first["period_end"]


def test_blank_filler_round2_payment_id_rejected(mvp_env):
    # Loop re-check 2026-12-14 ~18:09 Seat 1 LOW: four more blank /
    # no-glyph fillers outside every rejected category and outside
    # the first filler set — Egyptian hieroglyph full/half blanks
    # U+13441/U+13442 (Lo), ideographic half fill space U+303F (So),
    # musical null notehead U+1D159 (So) — keyed distinct journal
    # rows and extended again. Both entry points must reject them
    # and create nothing. Fails on pre-fix code (variants extend).
    import sincor2.platform_payments as pp

    first = pp.activate_subscription_idempotent(payment_id="PAY-1", **_kw())
    for bad in ("PAY-1\U00013441", "PAY-1\U00013442", "PAY-1\u303f",
                "PAY-1\U0001d159", "PAY\U00013441-1", "\U00013441"):
        for fn in (pp.activate_subscription, pp.activate_subscription_idempotent):
            with pytest.raises(ValueError):
                fn(payment_id=bad, **_kw())
    subs = pp.list_subscriptions(PAYER)
    assert len(subs) == 1
    assert _period_end() == first["period_end"]


def test_route_non_object_json_body_is_not_500(mvp_env, monkeypatch):
    # Loop re-check 2026-12-14 ~18:09 Seat 2 LOW: a non-object JSON
    # body (["x"], "hello", 123, true) crashed platform_verify on
    # data.get — an unhandled 500 reachable by any unauthenticated
    # caller. A non-dict body must be treated as empty and answered
    # through the normal error path. Fails on pre-fix code (raises
    # AttributeError under TESTING / 500 in production).
    client, billing, mvp = mvp_env
    monkeypatch.setattr(billing, "platform_verify_checkout",
                        lambda *a, **k: {"ok": False,
                                          "error": "payment_not_found"})
    for body in ('["x"]', '"hello"', '123', 'true'):
        r = client.post("/api/platform/verify", data=body,
                        content_type="application/json")
        assert r.status_code == 400, (body, r.status_code, r.data)


def test_route_activation_refusal_leaks_no_detail(mvp_env, monkeypatch):
    # Loop re-check 2026-12-14 ~18:09 Seat 2 LOW: the 409 branch
    # echoed str(e) verbatim, so a detail-carrying ValueError from
    # activation leaked its text. Only the known constant refusal
    # codes may be echoed; anything else returns a generic code.
    # Fails on pre-fix code (409 body contains the secret text).
    client, billing, mvp = mvp_env
    payload = _finalized_payload()
    monkeypatch.setattr(billing, "platform_verify_checkout",
                        lambda *a, **k: dict(payload))

    def _detail_boom(**k):
        raise UnicodeEncodeError("utf-8", "\ud800", 0, 1, "secret reason")

    monkeypatch.setattr(billing, "activate_subscription_idempotent",
                        _detail_boom)
    r = client.post("/api/platform/verify",
                    json={"payment_id": "PLAT-IDEM-1", "tx_hash": TX_A})
    assert r.status_code == 409, (r.status_code, r.data)
    assert b"secret reason" not in r.data
    assert b"activation_refused" in r.data

    def _known_boom(**k):
        raise ValueError("payment_id_binding_mismatch")

    monkeypatch.setattr(billing, "activate_subscription_idempotent",
                        _known_boom)
    r2 = client.post("/api/platform/verify",
                     json={"payment_id": "PLAT-IDEM-1", "tx_hash": TX_A})
    assert r2.status_code == 409, (r2.status_code, r2.data)
    assert b"payment_id_binding_mismatch" in r2.data


def test_route_concurrent_drives_fire_fulfillment_once(mvp_env, monkeypatch):
    # Loop re-check 2026-12-14 ~18:09 Seat 2 MEDIUM: the fulfillment
    # exactly-once gate was check-then-act — 8 barrier-started
    # concurrent drives of one finalized checkout all saw the order
    # not-yet-completed and each dispatched trigger_fulfillment
    # (2-3x observed), re-executing the delivery body. The route
    # must claim fulfillment atomically so exactly one concurrent
    # drive dispatches. Fails on pre-fix code (calls > 1).
    import sincor2.mvp_app as mvp_module
    import threading
    from concurrent.futures import ThreadPoolExecutor

    client, billing, mvp = mvp_env
    calls = []
    lock = threading.Lock()

    def _count(*a, **k):
        with lock:
            calls.append(1)

    monkeypatch.setattr(billing, "trigger_fulfillment", _count)
    payload = _finalized_payload()
    monkeypatch.setattr(billing, "platform_verify_checkout",
                        lambda *a, **k: dict(payload))
    real_activation = billing.activate_subscription_idempotent
    barrier = threading.Barrier(8)

    def _sync_activation(**k):
        out = real_activation(**k)
        barrier.wait(timeout=30)
        return out

    monkeypatch.setattr(billing, "activate_subscription_idempotent",
                        _sync_activation)

    def drive(_):
        c = mvp_module.app.test_client()
        return c.post("/api/platform/verify",
                      json={"payment_id": "PLAT-IDEM-1",
                            "tx_hash": TX_A}).status_code

    with ThreadPoolExecutor(max_workers=8) as ex:
        codes = list(ex.map(drive, range(8)))
    assert codes == [200] * 8, codes
    assert calls == [1], calls


def test_po_filler_payment_id_rejected(mvp_env):
    # Loop re-check 2026-12-16 Seat 2 MEDIUM: seven category-Po
    # gap/space fillers (Devanagari U+A8F9, Manichaean U+10AF6,
    # Newa U+1144E, Dives Akuru U+11945, Bhaiksuki U+11C44/U+11C45,
    # Kawi U+11F48) were in no reject set, survived NFC+NFKC, keyed
    # distinct journal rows and extended a second time — the same
    # class as the Lo/So fillers closed earlier, in a category the
    # filler list never covered. Both entry points must reject them
    # and create nothing. Fails on pre-fix code (variants extend).
    import sincor2.platform_payments as pp

    first = pp.activate_subscription_idempotent(payment_id="PAY-1", **_kw())
    fillers = ("꣹", "𐫶", "\U0001144e", "𑥅",
               "𑱄", "𑱅", "𑽈")
    for filler in fillers:
        for bad in ("PAY-1" + filler, "PAY" + filler + "-1", filler):
            for fn in (pp.activate_subscription,
                       pp.activate_subscription_idempotent):
                with pytest.raises(ValueError):
                    fn(payment_id=bad, **_kw())
    subs = pp.list_subscriptions(PAYER)
    assert len(subs) == 1
    assert _period_end() == first["period_end"]


def _insert_legacy_row(pp, *, row_id, wallet, plan_id, period_end,
                       last_payment_id):
    from datetime import datetime, timezone

    now = datetime.now(timezone.utc)
    with pp._conn() as conn:
        conn.execute(
            """INSERT INTO platform_subscriptions
               (id, wallet, email, plan_id, product_name, token, status,
                period_start, period_end, last_tx_hash, last_payment_id,
                created_at, updated_at)
               VALUES (?, ?, ?, ?, ?, ?, 'active', ?, ?, ?, ?, ?, ?)""",
            (row_id, wallet, "buyer@test.com", plan_id,
             "Professional", "AXM", now.isoformat(), period_end, TX_A,
             last_payment_id, now.isoformat(), now.isoformat()),
        )
        conn.commit()


def test_checksum_case_legacy_row_extended_not_duplicated(mvp_env):
    # Loop re-check 2026-12-16 Seat 1 LOW: the legacy helpers match
    # LOWER(wallet)=? (legacy rows may store checksum-case wallets),
    # but the fresh-payment existing-row lookup matched wallet
    # exactly — a NEW payment from a wallet with a checksum-case
    # legacy row created a second active row instead of extending
    # the legacy row, losing the stacking. Fails on pre-fix code
    # (two active rows; legacy row untouched).
    import sincor2.platform_payments as pp
    from datetime import datetime, timedelta, timezone

    lower = "0x" + "ab" * 20
    checksum = "0x" + "Ab" * 20
    legacy_end = (datetime.now(timezone.utc)
                  + timedelta(days=30)).isoformat()
    _insert_legacy_row(pp, row_id="sub_checksum1", wallet=checksum,
                       plan_id="intel", period_end=legacy_end,
                       last_payment_id="OLD-PAY")

    result = pp.activate_subscription_idempotent(
        payment_id="S1-NEW-PAY", **_kw(wallet=lower))
    assert result["subscription_id"] == "sub_checksum1", result
    expected_end = (datetime.fromisoformat(legacy_end)
                    + timedelta(days=30)).isoformat()
    assert result["period_end"] == expected_end, result
    subs = pp.list_subscriptions(lower)
    assert len(subs) == 1
    assert subs[0]["id"] == "sub_checksum1"
    assert subs[0]["period_end"] == expected_end


def test_checksum_case_legacy_row_cancelled_on_plan_change(mvp_env):
    # Loop re-check 2026-12-16 Seat 1 LOW (companion): the
    # cancel_plan_ids UPDATE also matched wallet exactly, so a plan
    # change silently left a checksum-case legacy row active.
    # Fails on pre-fix code (legacy row stays active).
    import sincor2.platform_payments as pp
    from datetime import datetime, timedelta, timezone

    lower = "0x" + "cd" * 20
    checksum = "0x" + "Cd" * 20
    legacy_end = (datetime.now(timezone.utc)
                  + timedelta(days=30)).isoformat()
    _insert_legacy_row(pp, row_id="sub_checksum2", wallet=checksum,
                       plan_id="plan-a", period_end=legacy_end,
                       last_payment_id="OLD-PAY-2")

    kw = _kw(wallet=lower)
    kw["plan_id"] = "plan-b"
    pp.activate_subscription_idempotent(
        payment_id="S1-PLAN-CHANGE", cancel_plan_ids=("plan-a",), **kw)
    with pp._conn() as conn:
        status = conn.execute(
            "SELECT status FROM platform_subscriptions "
            "WHERE id='sub_checksum2'").fetchone()["status"]
    assert status == "cancelled"
    # cancel_wallet_subscriptions sees the checksum row too (the
    # count also includes the plan-b row just created above).
    _insert_legacy_row(pp, row_id="sub_checksum3", wallet=checksum,
                       plan_id="plan-a", period_end=legacy_end,
                       last_payment_id="OLD-PAY-3")
    assert pp.cancel_wallet_subscriptions(lower) == 2
    with pp._conn() as conn:
        status3 = conn.execute(
            "SELECT status FROM platform_subscriptions "
            "WHERE id='sub_checksum3'").fetchone()["status"]
    assert status3 == "cancelled"


def test_wallet_type_and_whitespace_normalized(mvp_env):
    # Loop re-check 2026-12-16 Seat 2 LOW: the entry points called
    # wallet.lower() with no type or whitespace handling — a
    # non-str wallet raised a bare AttributeError (not the
    # ValueError contract), and a whitespace-padded wallet was
    # stored verbatim as a separate subscription identity invisible
    # to the canonical wallet. Fails on pre-fix code.
    import sincor2.platform_payments as pp

    for bad_wallet in (None, 123, ["x"]):
        for fn in (pp.activate_subscription,
                   pp.activate_subscription_idempotent):
            with pytest.raises(ValueError):
                fn(payment_id="PAY-W1", **_kw(wallet=bad_wallet))
    assert pp.list_subscriptions(PAYER) == []

    result = pp.activate_subscription_idempotent(
        payment_id="PAY-W2", **_kw(wallet="  " + PAYER + "  "))
    assert result["wallet"] == PAYER.lower()
    subs = pp.list_subscriptions(PAYER)
    assert len(subs) == 1
    assert subs[0]["wallet"] == PAYER.lower()


def test_non_positive_period_days_rejected(mvp_env):
    # Loop re-check 2026-12-16 Seat 2 LOW: period_days=-30 created
    # an already-expired row still marked active. Both entry points
    # must reject period_days <= 0 and create nothing. Fails on
    # pre-fix code (expired "active" row created).
    import sincor2.platform_payments as pp

    for bad_days in (0, -30):
        for fn in (pp.activate_subscription,
                   pp.activate_subscription_idempotent):
            with pytest.raises(ValueError):
                fn(payment_id="PAY-D1", period_days=bad_days, **_kw())
    assert pp.list_subscriptions(PAYER) == []

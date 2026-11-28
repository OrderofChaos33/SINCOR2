"""W-227 — treasury inflow dedupe must not depend on tx_hash existing.

DEFECT (hunt 76): record_inflow only deduped `if tx_hash:`. Two real
caller shapes pass no hash — the wash-guard clearance re-book
(wash_guard.clear_wash_anomaly, via record_platform_fee_inflow with no
tx_hash argument) and the activity-engine fee booking for
non-broadcast settlements (tx_hash=None) — so a retry of either
appended a second realized row and inflated the 24h treasury KPI
(PoC: usd_realized_24h 20.0 booked vs 12.5 real).

FIX: hash-less bookings dedupe on the hash-independent booking key
(source, note, amount, asset, projected, supersedes) against other
hash-less rows. The hashed key is unchanged.

These tests fail on the pre-fix code (a, d) and pass after it.
"""
from __future__ import annotations

import pytest

import sincor2.treasury_inflow as ti
from sincor2.treasury_settlement import record_platform_fee_inflow


@pytest.fixture()
def iso(tmp_path, monkeypatch):
    monkeypatch.setattr(ti, "_LEDGER_PATH", tmp_path / "ledger.jsonl")
    yield tmp_path / "ledger.jsonl"


def _rows():
    return ti._read_ledger_events()


def test_a_identical_no_tx_booking_counts_once(iso):
    """(a) The same hash-less booking recorded twice is one booking:
    the second call returns the existing event and appends nothing."""
    kw = dict(asset="AXM", source="a2a_settlement", tx_hash=None,
              note="platform fee task=T-NOTX", projected=False)
    e1 = ti.record_inflow(5.0, **kw)
    e2 = ti.record_inflow(5.0, **kw)
    assert e2.event_id == e1.event_id
    assert len(_rows()) == 1
    summary = ti.ledger_summary_24h()
    assert summary["usd_realized_24h"] == pytest.approx(5.0)


def test_b_distinct_no_tx_bookings_both_count(iso):
    """(b) Genuinely distinct hash-less bookings are NOT collapsed:
    a different task (different note) is a different booking, and two
    re-books superseding DIFFERENT projected events are different
    bookings even when every other field matches."""
    ti.record_inflow(5.0, asset="AXM", source="a2a_settlement", tx_hash=None,
                     note="platform fee task=T-ONE", projected=False)
    ti.record_inflow(5.0, asset="AXM", source="a2a_settlement", tx_hash=None,
                     note="platform fee task=T-TWO", projected=False)
    assert len(_rows()) == 2

    note = "platform fee task=T-REBOOK [realized on wash-anomaly clearance]"
    ti.record_inflow(2.5, asset="AXM", source="a2a_settlement", tx_hash=None,
                     note=note, projected=False, supersedes="proj-A")
    ti.record_inflow(2.5, asset="AXM", source="a2a_settlement", tx_hash=None,
                     note=note, projected=False, supersedes="proj-B")
    assert len(_rows()) == 4
    summary = ti.ledger_summary_24h()
    assert summary["usd_realized_24h"] == pytest.approx(15.0)


def test_c_hashed_path_unchanged(iso):
    """(c) The hashed dedupe behaves exactly as before: an identical
    hashed booking dedupes, and a hashed booking is never collapsed
    into a hash-less row with otherwise-identical fields (the hash
    stays part of a hashed booking's identity)."""
    tx = "0x" + "ab" * 32
    kw = dict(asset="AXM", source="a2a_settlement",
              note="platform fee task=T-HASH", projected=False)
    h1 = ti.record_inflow(5.0, tx_hash=tx, **kw)
    h2 = ti.record_inflow(5.0, tx_hash=tx, **kw)
    assert h2.event_id == h1.event_id
    assert len(_rows()) == 1

    n1 = ti.record_inflow(5.0, tx_hash=None, **kw)
    assert n1.event_id != h1.event_id
    assert len(_rows()) == 2


def test_d_wash_rebook_shape_end_to_end(iso):
    """(d) The full hunt-76 PoC through the real caller rail:
    hashed control + hash-less duplicate + wash-clearance re-book x2
    must total 12.5 realized, not 20.0."""
    tx = "0x" + "ab" * 32
    ti.record_inflow(5.0, asset="AXM", source="a2a_settlement", tx_hash=tx,
                     note="platform fee task=T-CTRL", projected=False)
    ti.record_inflow(5.0, asset="AXM", source="a2a_settlement", tx_hash=tx,
                     note="platform fee task=T-CTRL", projected=False)

    ti.record_inflow(5.0, asset="AXM", source="a2a_settlement", tx_hash=None,
                     note="platform fee task=T-NOTX", projected=False)
    ti.record_inflow(5.0, asset="AXM", source="a2a_settlement", tx_hash=None,
                     note="platform fee task=T-NOTX", projected=False)

    proj = record_platform_fee_inflow(
        fee_amount=2.5, asset="AXM", source="a2a_settlement",
        tx_hash="0x" + "cd" * 32, task_id="T-WASH", projected=True)
    assert proj is not None
    note = ("platform fee task=T-WASH [realized on wash-anomaly clearance "
            "by poster EIP-191 acceptance; supersedes projected booking]")
    r1 = record_platform_fee_inflow(
        fee_amount=2.5, asset="AXM", source="a2a_settlement",
        task_id="T-WASH", note=note, projected=False,
        supersedes=proj["event_id"])
    r2 = record_platform_fee_inflow(
        fee_amount=2.5, asset="AXM", source="a2a_settlement",
        task_id="T-WASH", note=note, projected=False,
        supersedes=proj["event_id"])
    assert r1 is not None and r2 is not None
    assert r2["event_id"] == r1["event_id"]

    summary = ti.ledger_summary_24h()
    assert summary["usd_realized_24h"] == pytest.approx(12.5), summary
    assert summary["usd_projected_24h"] == pytest.approx(0.0), summary

"""BountyPool.settlement_activity: terminal events counted by event time.

The public activity figures read settlements from the persistent pool
ledger (founder fix 2026-12-11): a "spent" history transition is a
settlement, a "released" transition is an unspent closure, and each is
counted in the window containing its own timestamp — never by when the
allocation or task was created.
"""
from __future__ import annotations

import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))
if str(ROOT / "src") not in sys.path:
    sys.path.insert(0, str(ROOT / "src"))

MIN = 60_000


@pytest.fixture()
def pool(tmp_path):
    from sincor2.a2a_bounty_pool import reset_bounty_pool

    p = reset_bounty_pool(path=str(tmp_path / "pool.json"),
                          reserve_axm=1_000.0)
    p.fund()
    return p


def _alloc(pool, task_id, terminal=None, at=None):
    """Allocate (+ terminal transition now), then restamp the event.

    NOTE: every pool mutator reloads the ledger from disk (W-193), so
    a restamp is only durable if no mutator runs after it — callers
    restamp via _restamp() after ALL mutations are done.
    """
    rec = pool.allocate(task_id, 1.0, reason="settlement activity test")
    if terminal == "spent":
        pool.spend(rec["allocation_id"])
    elif terminal == "released":
        pool.release(rec["allocation_id"])
    return rec["allocation_id"]


def _restamp(pool, allocation_id, at):
    pool._allocations[allocation_id]["history"][-1]["at"] = at


def test_empty_pool_reports_zero(pool):
    assert pool.settlement_activity(0, 10**15) == {"settled": 0, "released": 0}


def test_counts_terminal_events_by_event_time(pool):
    now = 1_800_000_000_000
    a = _alloc(pool, "a", "spent")
    b = _alloc(pool, "b", "spent")
    c = _alloc(pool, "c", "released")
    _alloc(pool, "d")  # still allocated: never a closure
    _restamp(pool, a, now - 5 * MIN)
    _restamp(pool, b, now - 90 * MIN)  # outside 1h, inside 2h
    _restamp(pool, c, now - 10 * MIN)
    assert pool.settlement_activity(now - 60 * MIN, now) == {
        "settled": 1, "released": 1}
    assert pool.settlement_activity(now - 120 * MIN, now) == {
        "settled": 2, "released": 1}


def test_window_bounds_are_inclusive(pool):
    start, end = 1_000_000, 2_000_000
    a = _alloc(pool, "a", "spent")
    b = _alloc(pool, "b", "spent")
    c = _alloc(pool, "c", "spent")
    d = _alloc(pool, "d", "released")
    _restamp(pool, a, start)
    _restamp(pool, b, end)
    _restamp(pool, c, end + 1)
    _restamp(pool, d, start - 1)
    assert pool.settlement_activity(start, end) == {"settled": 2, "released": 0}

"""Honest activity metrics (stream C): seeded ground-truth tests.

Seeds the auction store, the bounty-pool ledger, and the fee ledger with
a known scenario, hits GET /v1/a2a/activity, and asserts every returned
figure matches the seeded ground truth exactly. Also covers the empty
state (all zeros, correct labels, disclaimer).

Settlement semantics (founder fix 2026-12-11): settlements are counted
from the PERSISTENT bounty-pool ledger by settlement time — a pool
allocation's terminal "spent" transition is a settlement (the backed
bounty was paid out), a "released" transition is a closure that returned
the backing unspent. The old board-cohort definition (tasks CREATED in
the window that are now settled) read ~0 on the public page because the
board is a live working set: settled tasks rotate off it, and a task
created before the window but settled inside it was invisible.
"""

from __future__ import annotations

import json
import os
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))
if str(ROOT / "src") not in sys.path:
    sys.path.insert(0, str(ROOT / "src"))


# ---------------------------------------------------------------------------
# Ground-truth scenario (all values hand-computed below).
#
# Board tasks (fabric store — drives auctions, bids, active agents):
#   In-window (created ~30 min ago): t1 settled, t2 settled, t3 expired,
#   t4 open, t6 failed. Out-of-window: t5 settled (100 min ago).
#   In-window bids: t1: 10/9/8, t2: 20/18, t3: 5. Out: t5: 50.
#
# Pool ledger (drives settlement_rate by EVENT time):
#   t1 spent at now-5m, t2 spent at now-10m,
#   t7 spent at now-5m — created 100 min ago and NOT on the board at
#       all: the regression case for the cohort bug.
#   t3 released at now-15m, t6 released at now-20m (closures, unspent),
#   t5 spent at now-100m (outside 1h, inside 2h),
#   t4 still allocated (no closure in any window).
#
# Fee ledger (5% of settlements): 0.5 AXM (t1) + 1.0 AXM (t2), in window.
# Decoys (must be EXCLUDED): projected fee, non-AXM fee, non-fee inflow,
#                            out-of-window fee entry.
#
# Ground truth, 1h window:
#   auctions_opened = 5          -> auctions_per_hour = 5.0
#   bid_volume_axm  = 70.0       (6 bids)
#   settlement_rate = 3/5 = 0.6  (settled 3: t1,t2,t7; closed 5: +t3,t6)
#   fees            = 1.5 AXM    (2 events)
#   active_agents   = 7 (agent-a..d, poster-x, poster-y, poster-z)
#
# Ground truth, 2h window:
#   auctions_opened = 6, volume = 120.0, fees = 4.0 (3 events),
#   settlement_rate = 4/6 = 0.6667 (t5's spend enters), active = 9.
# ---------------------------------------------------------------------------

MIN = 60_000


def _seed_store(now_ms: int):
    from sincor2.a2a_inbound import reset_fabric

    fabric = reset_fabric()
    t = now_ms - 30 * MIN
    old = now_ms - 100 * MIN  # outside the 1h window, inside the 2h window

    def task(task_id, state, created, **kw):
        row = {
            "task_id": task_id,
            "skill": "test-skill",
            "state": state,
            "created_at": created,
            "bounty_axm": 1.0,
            "poster_id": None,
            "assigned_to": None,
        }
        row.update(kw)
        fabric.tasks[task_id] = row

    def bid(bid_id, task_id, agent_id, amount, received):
        fabric.bids[bid_id] = {
            "bid_id": bid_id,
            "task_id": task_id,
            "agent_id": agent_id,
            "bid_axm": amount,
            "received_at": received,
            "revealed": True,
        }

    task("t1", "settled", t, winning_bid_axm=10.0, assigned_to="agent-a",
         poster_id="poster-x", settled_at=now_ms - 5 * MIN)
    task("t2", "settled", t, winning_bid_axm=20.0, assigned_to="agent-b",
         poster_id="poster-x", settled_at=now_ms - 10 * MIN)
    task("t3", "expired", t, poster_id="poster-y")
    task("t4", "open", t, poster_id="poster-y")
    task("t6", "failed", t, poster_id="poster-z")
    task("t5", "settled", old, winning_bid_axm=50.0, assigned_to="agent-e",
         poster_id="poster-old", settled_at=old)

    bid("b1", "t1", "agent-a", 10.0, t)
    bid("b2", "t1", "agent-b", 9.0, t)
    bid("b3", "t1", "agent-c", 8.0, t)
    bid("b4", "t2", "agent-b", 20.0, t)
    bid("b5", "t2", "agent-a", 18.0, t)
    bid("b6", "t3", "agent-d", 5.0, t)
    bid("b7", "t5", "agent-e", 50.0, old)


def _seed_pool(now_ms: int, tmp_path: Path):
    """Seed the persistent pool ledger with terminal events at known times.

    The endpoint must count these by their terminal-transition
    timestamps. History timestamps are rewritten after the real
    spend/release calls so the scenario clock is exact.
    """
    from sincor2.a2a_bounty_pool import reset_bounty_pool

    pool = reset_bounty_pool(path=str(tmp_path / "pool.json"),
                             reserve_axm=10_000.0)
    pool.fund()
    t = now_ms - 30 * MIN
    old = now_ms - 100 * MIN

    # NOTE: every pool mutator reloads the ledger from disk (W-193),
    # wiping in-memory restamps — so all mutations run first and every
    # timestamp is restamped as the final step.
    def alloc(task_id, terminal=None):
        rec = pool.allocate(task_id, 1.0, reason="activity test seed")
        if terminal == "spent":
            pool.spend(rec["allocation_id"])
        elif terminal == "released":
            pool.release(rec["allocation_id"])
        return rec["allocation_id"]

    ids = {
        "t1": alloc("t1", "spent"),
        "t2": alloc("t2", "spent"),
        # Settled inside the window, created outside it, absent from
        # the board: invisible under the old cohort definition.
        "t7": alloc("t7", "spent"),
        "t3": alloc("t3", "released"),
        "t6": alloc("t6", "released"),
        "t5": alloc("t5", "spent"),
        "t4": alloc("t4"),  # still allocated: not a closure in any window
    }
    terminal_at = {
        "t1": now_ms - 5 * MIN, "t2": now_ms - 10 * MIN,
        "t7": now_ms - 5 * MIN, "t3": now_ms - 15 * MIN,
        "t6": now_ms - 20 * MIN, "t5": old,
    }
    created_at = {
        "t1": t, "t2": t, "t7": old, "t3": t, "t6": t, "t5": old, "t4": t,
    }
    for task_id, alloc_id in ids.items():
        record = pool._allocations[alloc_id]
        record["created_at"] = created_at[task_id]
        record["history"][0]["at"] = created_at[task_id]
        if task_id in terminal_at:
            record["history"][-1]["at"] = terminal_at[task_id]
    return pool


def _seed_fees(ledger_path: Path):
    from sincor2.treasury_settlement import record_platform_fee_inflow

    # The honest 5% fee entries the endpoint must pick up.
    assert record_platform_fee_inflow(
        fee_amount=0.5, asset="AXM", source="a2a_settlement", task_id="t1")
    assert record_platform_fee_inflow(
        fee_amount=1.0, asset="AXM", source="a2a_settlement", task_id="t2")

    # Decoys — must NOT appear in the figures:
    # 1. projected (not realized) fee
    from sincor2.treasury_inflow import record_inflow
    record_inflow(999.0, asset="AXM", source="a2a_settlement",
                  note="platform fee task=tX", projected=True)
    # 2. non-AXM fee
    record_inflow(1.0, asset="USDC", source="a2a_settlement",
                  note="platform fee task=tX", projected=False)
    # 3. realized AXM inflow that is NOT a platform-fee entry
    record_inflow(100.0, asset="AXM", source="defi_swarms",
                  note="swap inflow", projected=False)
    # 4. a real fee entry, but outside the 1h window (100 min ago;
    #    inside the 2h window, so the window parameter is exercised)
    old_ts = (datetime.now(timezone.utc) - timedelta(minutes=100)).isoformat()
    with ledger_path.open("a", encoding="utf-8") as fh:
        fh.write(json.dumps({
            "ts": old_ts, "amount": 2.5, "asset": "AXM",
            "source": "a2a_settlement", "usd_estimate": 2.5,
            "tx_hash": None, "note": "platform fee task=t5", "projected": False,
        }) + "\n")


@pytest.fixture()
def app(tmp_path, monkeypatch):
    ledger = tmp_path / "fees.jsonl"
    import sincor2.treasury_inflow as inflow_mod

    monkeypatch.setattr(inflow_mod, "_LEDGER_PATH", ledger)

    from sincor2.a2a_inbound import _now_ms

    now_ms = _now_ms()
    _seed_store(now_ms)
    _seed_pool(now_ms, tmp_path)
    _seed_fees(ledger)

    from flask import Flask
    from sincor2.a2a_inbound_ext import mount

    flask_app = Flask("activity_test")
    flask_app.config["TESTING"] = True
    assert mount(flask_app) is True
    flask_app.test_client()  # ensure app boots
    return flask_app


def _get(flask_app, path):
    resp = flask_app.test_client().get(path)
    assert resp.status_code == 200, resp.get_data(as_text=True)[:400]
    return resp.get_json()


def test_activity_matches_seeded_ground_truth(app):
    data = _get(app, "/v1/a2a/activity")

    assert data["disclaimer"] == (
        "Marketplace ledger activity; not onchain trading volume.")
    # "not onchain trading volume" — the endpoint must never wear that label.
    body = json.dumps(data).lower()
    assert "trading volume" not in body.replace(
        "not onchain trading volume", "")

    aph = data["auctions_per_hour"]
    assert aph["value"] == 5.0
    assert aph["source"] == "ledger"
    assert aph["auctions_opened"] == 5

    vol = data["bid_volume_axm"]
    assert vol["value"] == 70.0
    assert vol["source"] == "ledger"
    assert vol["bids"] == 6

    rate = data["settlement_rate"]
    assert rate["value"] == 0.6
    assert rate["source"] == "ledger"
    assert rate["settled"] == 3
    assert rate["closed"] == 5

    fees = data["fees_to_treasury_axm"]
    assert fees["value"] == 1.5
    assert fees["source"] == "ledger"
    assert fees["fee_events"] == 2

    active = data["active_agents"]
    assert active["value"] == 7
    assert active["source"] == "ledger"


def test_activity_rolling_window_2h(app):
    data = _get(app, "/v1/a2a/activity?window_hours=2")
    assert data["auctions_per_hour"]["value"] == 3.0  # 6 opened / 2h
    assert data["auctions_per_hour"]["auctions_opened"] == 6
    assert data["bid_volume_axm"]["value"] == 120.0
    assert data["settlement_rate"]["value"] == 0.6667  # 4 settled / 6 closed
    assert data["settlement_rate"]["settled"] == 4
    assert data["settlement_rate"]["closed"] == 6
    assert data["fees_to_treasury_axm"]["value"] == 4.0
    assert data["fees_to_treasury_axm"]["fee_events"] == 3
    assert data["active_agents"]["value"] == 9


def test_activity_settlement_uses_settlement_time_not_cohort(app):
    """Regression for the 2026-12-11 public-page zero.

    t7 settled inside the window but was created outside it and is not
    on the board at all. The old cohort definition (tasks created in
    the window that are now settled) could never count it — and read
    ~0 in production because the board only holds the live working
    set. The ledger count must include it.
    """
    from sincor2.a2a_inbound import get_fabric

    assert "t7" not in get_fabric().tasks
    data = _get(app, "/v1/a2a/activity?window_hours=1")
    assert data["settlement_rate"]["settled"] == 3
    assert data["settlement_rate"]["closed"] == 5


def _seed_pool_24h(now_ms: int, tmp_path: Path):
    from sincor2.a2a_bounty_pool import reset_bounty_pool

    pool = reset_bounty_pool(path=str(tmp_path / "pool24.json"),
                             reserve_axm=10_000.0)
    pool.fund()
    hour = 60 * MIN

    def alloc(task_id, terminal):
        rec = pool.allocate(task_id, 1.0, reason="activity 24h seed")
        if terminal == "spent":
            pool.spend(rec["allocation_id"])
        elif terminal == "released":
            pool.release(rec["allocation_id"])
        return rec["allocation_id"]

    # Mutations first, restamps last (pool mutators reload from disk).
    w1 = alloc("w1", "spent")
    w2 = alloc("w2", "released")
    w3 = alloc("w3", "spent")
    pool._allocations[w1]["history"][-1]["at"] = now_ms - 23 * hour  # in 24h
    pool._allocations[w2]["history"][-1]["at"] = now_ms - 23 * hour  # in 24h
    pool._allocations[w3]["history"][-1]["at"] = now_ms - 25 * hour  # in 48h
    return pool


def test_activity_settlement_window_24h(tmp_path, monkeypatch):
    """The 24h window the public pages request, honored end to end."""
    ledger = tmp_path / "fees24.jsonl"
    ledger.write_text("", encoding="utf-8")
    import sincor2.treasury_inflow as inflow_mod

    monkeypatch.setattr(inflow_mod, "_LEDGER_PATH", ledger)

    from flask import Flask
    from sincor2.a2a_inbound import _now_ms, reset_fabric
    from sincor2.a2a_inbound_ext import mount

    flask_app = Flask("activity_24h_test")
    flask_app.config["TESTING"] = True
    mount(flask_app)
    reset_fabric()  # drop mount()'s seed listings; figures below are pool-only

    now_ms = _now_ms()
    _seed_pool_24h(now_ms, tmp_path)

    data = _get(flask_app, "/v1/a2a/activity?window_hours=24")
    assert data["window"]["hours"] == 24.0
    assert data["settlement_rate"]["settled"] == 1
    assert data["settlement_rate"]["closed"] == 2
    assert data["settlement_rate"]["value"] == 0.5

    data = _get(flask_app, "/v1/a2a/activity?window_hours=48")
    assert data["settlement_rate"]["settled"] == 2
    assert data["settlement_rate"]["closed"] == 3
    assert data["settlement_rate"]["value"] == 0.6667


def test_activity_empty_state(tmp_path, monkeypatch):
    ledger = tmp_path / "empty.jsonl"
    ledger.write_text("", encoding="utf-8")
    import sincor2.treasury_inflow as inflow_mod

    monkeypatch.setattr(inflow_mod, "_LEDGER_PATH", ledger)

    from sincor2.a2a_inbound import reset_fabric

    reset_fabric()  # clean, empty store

    from flask import Flask
    from sincor2.a2a_inbound_ext import mount

    flask_app = Flask("activity_empty_test")
    flask_app.config["TESTING"] = True
    mount(flask_app)
    # mount() seeds 12 probation listings into an empty store; the empty
    # state is what comes AFTER clearing — reset so the route reads nothing.
    from sincor2.a2a_inbound import reset_fabric

    reset_fabric()
    from sincor2.a2a_bounty_pool import reset_bounty_pool

    reset_bounty_pool(path=str(tmp_path / "empty-pool.json"))
    data = _get(flask_app, "/v1/a2a/activity")

    assert data["disclaimer"] == (
        "Marketplace ledger activity; not onchain trading volume.")
    assert data["auctions_per_hour"]["value"] == 0.0
    assert data["auctions_per_hour"]["source"] == "ledger"
    assert data["bid_volume_axm"]["value"] == 0.0
    assert data["bid_volume_axm"]["source"] == "ledger"
    assert data["settlement_rate"]["value"] == 0.0
    assert data["settlement_rate"]["source"] == "ledger"
    assert data["settlement_rate"]["settled"] == 0
    assert data["settlement_rate"]["closed"] == 0
    assert data["fees_to_treasury_axm"]["value"] == 0.0
    assert data["fees_to_treasury_axm"]["source"] == "ledger"
    assert data["fees_to_treasury_axm"]["fee_events"] == 0
    assert data["active_agents"]["value"] == 0
    assert data["active_agents"]["source"] == "ledger"

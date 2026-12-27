"""AXM Activity Engine — gasless auction loop end to end."""
from __future__ import annotations

import json
import os
import time

# Sealed-bid windows are read at sincor2.a2a_inbound_market import time;
# 1000ms is the enforced minimum, so tests exercise the REAL
# commit -> wait -> reveal -> close -> settle path on a short clock.
os.environ["SINCOR_SEALED_COMMIT_WINDOW_MS"] = "1000"
os.environ["SINCOR_SEALED_REVEAL_WINDOW_MS"] = "1000"

import pytest  # noqa: E402

from sincor2 import activity_engine  # noqa: E402

COHORT = "axm-engine-bidder-t1,axm-engine-bidder-t2,axm-engine-bidder-t3"


@pytest.fixture
def engine_env(tmp_path, monkeypatch):
    from sincor2.a2a_inbound import reset_fabric
    from sincor2.onchain.stake_ledger import reset_stake_ledger
    from sincor2 import treasury_inflow

    reset_fabric()
    reset_stake_ledger(path=str(tmp_path / "stake.json"))
    activity_engine.reset_catalog_cache()
    # Sealed-bid windows are frozen at sincor2.a2a_inbound_market import
    # time.  The module-level env override above only takes effect when
    # this file is imported before any module that pulls in the market
    # module; when another suite (e.g. test_w89_wash_guard) is collected
    # first, the 5-minute default sticks and the cycle-driving tests below
    # hang past their 40s timeouts.  Pin the globals per-test so the
    # suite is green regardless of collection order.
    import sincor2.a2a_inbound_market as _mkt
    monkeypatch.setattr(_mkt, "COMMIT_WINDOW_MS", 1000)
    monkeypatch.setattr(_mkt, "REVEAL_WINDOW_MS", 1000)
    monkeypatch.setenv("SINCOR_ACTIVITY_ENGINE_STATE",
                       str(tmp_path / "ae_state.json"))
    monkeypatch.setenv("SINCOR_ACTIVITY_COHORT_IDS", COHORT)
    monkeypatch.setenv("SINCOR_ACTIVITY_MAX_IN_FLIGHT", "10")
    monkeypatch.setenv("SINCOR_ACTIVITY_MAX_NEW_PER_CYCLE", "1")
    monkeypatch.setenv("SINCOR_ACTIVITY_STAKE_AXM", "10")
    monkeypatch.setattr(treasury_inflow, "_LEDGER_PATH",
                        tmp_path / "treasury_inflow.jsonl")
    yield tmp_path


def _drive_until_done(task_keys, timeout=40):
    """Run non-posting cycles until every task_key leaves in_flight."""
    deadline = time.time() + timeout
    while time.time() < deadline:
        activity_engine.run_cycle(post=False)
        state = activity_engine.load_state()
        if all(k not in state["in_flight"] for k in task_keys):
            return state
        time.sleep(0.2)
    raise TimeoutError(f"tasks did not finish: {task_keys}")


def _drive_until_assigned(task_keys, timeout=40):
    """Run non-posting cycles until every task_key's fabric task is
    assigned.  Since the settlement deliverable gate (2026-12-27) the
    engine can no longer settle its own tasks, so assignment — not
    settlement — is the terminal engine-driven state."""
    from sincor2.a2a_inbound import get_fabric
    deadline = time.time() + timeout
    while time.time() < deadline:
        activity_engine.run_cycle(post=False)
        state = activity_engine.load_state()
        fabric = get_fabric()
        done = True
        for key in task_keys:
            rec = state["in_flight"].get(key)
            if rec is None:
                continue
            task = fabric.tasks.get(rec["tsk_id"]) or {}
            if task.get("state") != "assigned":
                done = False
        if done:
            return state
        time.sleep(0.2)
    raise TimeoutError(f"tasks never assigned: {task_keys}")


def _fee_entries(tmp_path):
    path = tmp_path / "treasury_inflow.jsonl"
    if not path.is_file():
        return []
    return [json.loads(line) for line in
            path.read_text(encoding="utf-8").splitlines() if line.strip()]


def test_catalog_loads_1000_unique_tasks(engine_env):
    catalog = activity_engine.load_catalog()
    assert len(catalog) == 1000
    keys = [t["task_key"] for t in catalog]
    assert len(set(keys)) == 1000
    first = catalog[0]
    assert first["skill"] and first["bounty_axm"] > 0


def test_full_cycle_commit_reveal_close_settle_fee(engine_env):
    """Full engine cycle under the settlement deliverable gate
    (2026-12-27): commit -> reveal -> close -> assignment all still
    work, but the engine's own bookkeeping record is refused as a
    deliverable, so the task NEVER settles, no payout stages, and no
    settlement fee is recorded.  (Before the gate this test asserted
    the opposite end state — settled, paid, fee booked — the exact
    mechanism behind the 4,573 artifact-less settlements found by
    the 2026-12-27 settlement-work audit.)"""
    tmp_path = engine_env
    from sincor2.a2a_inbound import get_fabric

    summary = activity_engine.run_cycle()
    assert summary["posted"], "first cycle must post a task"
    task_key = summary["posted"][0]
    state = activity_engine.load_state()
    assert state["next_index"] == 1  # durable cursor advanced exactly once
    tsk_id = state["in_flight"][task_key]["tsk_id"]

    # Idempotent commits: a second cycle inside the commit window must not
    # double-commit (it legitimately posts a second auction — pipelining).
    summary2 = activity_engine.run_cycle()
    assert summary2["posted"], "pipelining must post while capacity remains"
    task_key2 = summary2["posted"][0]
    fabric = get_fabric()
    commits = [k for k in fabric.commits if k.startswith(tsk_id + "\x00")]
    assert len(commits) == 3

    state = _drive_until_assigned([task_key, task_key2])
    # More cycles keep attempting the settle and keep being refused.
    for _ in range(3):
        activity_engine.run_cycle(post=False)
    state = activity_engine.load_state()
    assert state["settled_count"] == 0
    assert set(state["in_flight"]) == {task_key, task_key2}

    task = fabric.tasks[tsk_id]
    assert task["state"] == "assigned"
    winner = task["assigned_to"]
    assert winner in COHORT.split(",")
    assert not task.get("payout_axm")
    assert not task.get("settled_at")

    # No settlement, no fee: the treasury rail stays empty and the
    # engine's accumulated fee total stays zero.
    all_fees = [e for e in _fee_entries(tmp_path)
                if e.get("source") == "a2a_settlement"]
    assert all_fees == []
    assert state["fees_axm"] == 0


def test_loop_repeats_across_cycles_no_repeat_until_exhausted(engine_env):
    from sincor2.a2a_inbound import get_fabric

    posted_keys = []
    for _ in range(3):
        summary = activity_engine.run_cycle(post=False)
        # post manually one at a time to keep the test clock tight
        state = activity_engine.load_state()
        catalog = activity_engine.load_catalog()
        key = catalog[state["next_index"]]["task_key"]
        activity_engine.post_task(catalog[state["next_index"]], state)
        activity_engine.save_state(state)
        posted_keys.append(key)
    assert len(set(posted_keys)) == 3  # round-robin, no repeats

    state = _drive_until_assigned(posted_keys)
    # Settlement deliverable gate (2026-12-27): the loop still rotates
    # the catalog without repeats, but engine tasks no longer settle.
    assert state["settled_count"] == 0
    assert state["next_index"] == 3
    assert state["fees_axm"] == 0

    fabric = get_fabric()
    seed_keys = [t.get("seed_key") for t in fabric.tasks.values()]
    for key in posted_keys:
        assert seed_keys.count(f"activity-engine:{key}") == 1


def test_restart_resume_does_not_duplicate(engine_env):
    """Simulate a process restart mid-commit-window: the engine must resume
    the same auction (same task_key, one fabric task) and never skip or
    double-count the cursor."""
    from sincor2.a2a_inbound import get_fabric, reset_fabric
    from sincor2.onchain.stake_ledger import reset_stake_ledger

    summary = activity_engine.run_cycle()
    task_key = summary["posted"][0]
    state = activity_engine.load_state()
    assert state["next_index"] == 1
    assert len(state["in_flight"]) == 1

    # --- simulated restart: fresh process, same state file on disk ---
    reset_fabric()
    reset_stake_ledger(path=str(engine_env / "stake2.json"))
    activity_engine.reset_catalog_cache()

    summary2 = activity_engine.run_cycle(post=False)
    state2 = activity_engine.load_state()
    # Same task_key resumed (re-posted after the fabric wipe); cursor did
    # NOT consume a new catalog slot for the repost.
    assert list(state2["in_flight"].keys()) == [task_key]
    assert state2["next_index"] == 1
    assert state2["settled_count"] == 0

    fabric = get_fabric()
    matching = [t for t in fabric.tasks.values()
                if t.get("seed_key") == f"activity-engine:{task_key}"]
    assert len(matching) == 1  # exactly one live task for the key

    state2 = _drive_until_assigned([task_key])
    # Settlement deliverable gate (2026-12-27): the resumed auction
    # assigns but cannot settle on the engine's bookkeeping record;
    # the cursor still advanced exactly once total.
    assert state2["settled_count"] == 0
    assert state2["next_index"] == 1  # cursor advanced exactly once total


def test_seed_key_dedupe_no_double_post(engine_env):
    """Posting the same catalog task twice converges on one live task."""
    catalog = activity_engine.load_catalog()
    state = activity_engine.load_state()
    rec1 = activity_engine.post_task(catalog[0], state)
    rec2 = activity_engine.post_task(catalog[0], state)
    assert rec2["dedupe_hit"] is True
    assert rec1["tsk_id"] == rec2["tsk_id"]

    from sincor2.a2a_inbound import get_fabric
    fabric = get_fabric()
    live = [t for t in fabric.tasks.values()
            if t.get("seed_key") == "activity-engine:" + catalog[0]["task_key"]
            and t.get("state") in ("open", "auction")]
    assert len(live) == 1


def test_scheduler_registers_activity_engine_cycle(engine_env):
    from apscheduler.schedulers.background import BackgroundScheduler
    from sincor2.scheduler import _register_jobs

    sched = BackgroundScheduler(timezone="America/Chicago")
    try:
        registered = _register_jobs(sched)
    finally:
        if sched.running:
            sched.shutdown(wait=False)
    assert "activity_engine_cycle" in registered
    ids = {job.id for job in sched.get_jobs()}
    assert "activity_engine_cycle" in ids


def test_metrics_labels_gasless(engine_env):
    m = activity_engine.metrics()
    assert m["engine"] == "axm-activity-engine"
    assert m["mode"] == "gasless-ledger-only"
    assert m["catalog_size"] == 1000
    assert "no on-chain" in m["note"]


def test_settlement_capacity_matches_pair_cap(engine_env, monkeypatch):
    """Capacity is derived from the live anti-gaming pair cap, not guessed.

    Pinned at headroom 1.0: the derate is a separate, separately tested
    factor (test_settlement_capacity_derates_below_theoretical).
    """
    monkeypatch.setenv("SINCOR_ACTIVITY_POST_CAPACITY_HEADROOM", "1")
    from sincor2.axm_antigaming import max_pair_wins_per_window

    assert activity_engine.settlement_capacity_per_hour(3) == (
        3 * max_pair_wins_per_window()
    )
    assert activity_engine.settlement_capacity_per_hour(6) == (
        6 * max_pair_wins_per_window()
    )


def test_settlement_capacity_derates_below_theoretical(engine_env):
    """Paced capacity must sit BELOW cohort x pair cap (zero-slack fix).

    PR #835 paced posting at exactly cohort x pair_cap (12/hour for the
    production 6-agent cohort). Live measurement 2026-12-14 (post-fix
    allocation cohorts, 08:00-16:00 UTC) still showed ~18% of closed
    auctions expiring: the theoretical capacity assumes every cohort
    member wins evenly at the cap and wins never bunch inside the
    rolling window, and neither holds in production (one of six cohort
    members won 2 of 122 settled in the window; close-time cap
    re-validation shrinks the eligible set when wins bunch). The pacer
    therefore targets a derated capacity by default.
    """
    from sincor2.axm_antigaming import max_pair_wins_per_window

    cap = max_pair_wins_per_window()
    assert activity_engine.settlement_capacity_per_hour(6) == int(6 * cap * 0.75)
    assert activity_engine.settlement_capacity_per_hour(6) < 6 * cap
    assert activity_engine.settlement_capacity_per_hour(3) == int(3 * cap * 0.75)
    assert activity_engine.settlement_capacity_per_hour(1) >= 1


def test_settlement_capacity_headroom_one_is_identity(engine_env, monkeypatch):
    """Headroom 1.0 restores the exact PR #835 behaviour (rollback knob)."""
    monkeypatch.setenv("SINCOR_ACTIVITY_POST_CAPACITY_HEADROOM", "1")
    from sincor2.axm_antigaming import max_pair_wins_per_window

    assert activity_engine.settlement_capacity_per_hour(6) == (
        6 * max_pair_wins_per_window()
    )


def test_settlement_capacity_hour_override_beats_headroom(
        engine_env, monkeypatch):
    """The explicit per-hour override is an operator order, never derated."""
    monkeypatch.setenv("SINCOR_ACTIVITY_POST_CAPACITY_HEADROOM", "0.5")
    monkeypatch.setenv("SINCOR_ACTIVITY_POST_CAPACITY_PER_HOUR", "20")
    assert activity_engine.settlement_capacity_per_hour(6) == 20


def test_settlement_capacity_headroom_out_of_range_falls_back(
        engine_env, monkeypatch):
    """Garbage / out-of-range headroom falls back to the default derate."""
    from sincor2.axm_antigaming import max_pair_wins_per_window

    expected = int(6 * max_pair_wins_per_window() * 0.75)
    for bad in ("2", "0", "-1", "abc"):
        monkeypatch.setenv("SINCOR_ACTIVITY_POST_CAPACITY_HEADROOM", bad)
        assert activity_engine.settlement_capacity_per_hour(6) == expected


def test_post_budget_paces_after_burst(engine_env):
    """The engine may burst to start, then must spend only earned budget.

    Without pacing, a cycle could post up to ``max_new_per_cycle`` every
    two minutes (30/hour with the test's limit of one) while the cohort
    can only settle 6/hour. The bucket is what makes that impossible.
    """
    first = activity_engine.run_cycle()
    assert len(first["posted"]) == 1
    second = activity_engine.run_cycle()
    assert len(second["posted"]) == 1
    third = activity_engine.run_cycle()
    assert third["posted"] == [], "bucket must be exhausted after the burst"
    # Cohort of 3 x pair cap 2 = 6 theoretical, derated x0.75 -> 4.
    assert third["post_capacity_per_hour"] == 4
    assert third["post_tokens"] < 1.0


def test_guard_pauses_posting_when_settlement_rate_collapses(engine_env):
    """A bad trailing hour brakes new posts without touching in-flight work."""
    now_ms = int(time.time() * 1000)
    state = activity_engine.load_state()
    state["post_budget_since_ms"] = now_ms - 3_600_000
    state["expired_ts"] = [now_ms - 1000] * 10
    state["settled_ts"] = []
    state["last_post_ms"] = now_ms
    state["post_tokens"] = 0.0
    state["post_tokens_at_ms"] = now_ms
    activity_engine.save_state(state)

    summary = activity_engine.run_cycle()
    assert summary["guard_state"] == "paused"
    assert summary["post_brake"] == 0.0
    assert summary["posted"] == []


def test_bucket_refills_at_capacity_rate(engine_env):
    """At the derated 4/hour the bucket yields exactly 1 post per 15 min."""
    activity_engine.run_cycle()
    activity_engine.run_cycle()
    drained = activity_engine.run_cycle()
    assert drained["posted"] == []

    state = activity_engine.load_state()
    state["post_tokens_at_ms"] = int(state["post_tokens_at_ms"]) - 900_000
    activity_engine.save_state(state)

    refilled = activity_engine.run_cycle()
    assert len(refilled["posted"]) == 1
    assert refilled["post_capacity_per_hour"] == 4


def test_metrics_exposes_trailing_settlement_rate(engine_env):
    now_ms = int(time.time() * 1000)
    state = activity_engine.load_state()
    state["settled_ts"] = [now_ms - 1000] * 3
    state["expired_ts"] = [now_ms - 2000]
    activity_engine.save_state(state)

    m = activity_engine.metrics()
    assert m["settled_1h"] == 3
    assert m["expired_1h"] == 1
    assert m["closed_1h"] == 4
    assert abs(m["settlement_rate_1h"] - 0.75) < 1e-9
    assert m["post_capacity_per_hour"] >= 1

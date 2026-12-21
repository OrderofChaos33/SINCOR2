"""Task-volume scaling (2026-12-19): env-driven board cap, multi-poster
rotation, poster-scaled settlement capacity, env-sized bidder cohort.

The invariant under every test: with the new env vars unset, behaviour
is byte-for-byte the historical behaviour (board cap 200, single
poster ``axm-activity-engine``, six-agent cohort, capacity =
cohort x pair cap derated).
"""
from __future__ import annotations

import os

os.environ.setdefault("SINCOR_SEALED_COMMIT_WINDOW_MS", "1000")
os.environ.setdefault("SINCOR_SEALED_REVEAL_WINDOW_MS", "1000")

import pytest  # noqa: E402

from sincor2 import activity_engine  # noqa: E402
from sincor2.a2a_inbound import MAX_OPEN_TASKS, max_open_tasks  # noqa: E402

NEW_ENV = (
    "SINCOR_MAX_OPEN_TASKS",
    "SINCOR_ACTIVITY_POSTER_IDS",
    "SINCOR_ACTIVITY_BIDDER_COUNT",
)


@pytest.fixture(autouse=True)
def _clean_env(monkeypatch):
    """Every test starts from the unset-env (historical) baseline."""
    for name in NEW_ENV:
        monkeypatch.delenv(name, raising=False)


@pytest.fixture
def engine_env(tmp_path, monkeypatch):
    """Fabric + stake + state isolation, mirroring test_activity_engine."""
    from sincor2.a2a_inbound import reset_fabric
    from sincor2.onchain.stake_ledger import reset_stake_ledger
    from sincor2 import treasury_inflow

    reset_fabric()
    reset_stake_ledger(path=str(tmp_path / "stake.json"))
    activity_engine.reset_catalog_cache()
    monkeypatch.setenv("SINCOR_ACTIVITY_ENGINE_STATE",
                       str(tmp_path / "ae_state.json"))
    monkeypatch.setattr(treasury_inflow, "_LEDGER_PATH",
                        tmp_path / "treasury_inflow.jsonl")
    yield tmp_path


# ---------------------------------------------------------------------------
# 1. Board cap: SINCOR_MAX_OPEN_TASKS
# ---------------------------------------------------------------------------

def test_max_open_tasks_default_is_historical_200():
    assert MAX_OPEN_TASKS == 200
    assert max_open_tasks() == 200


def test_max_open_tasks_env_override(monkeypatch):
    monkeypatch.setenv("SINCOR_MAX_OPEN_TASKS", "5000")
    assert max_open_tasks() == 5000
    monkeypatch.setenv("SINCOR_MAX_OPEN_TASKS", "1")
    assert max_open_tasks() == 1


@pytest.mark.parametrize("bad", ["abc", "", "0", "-7", "2.5"])
def test_max_open_tasks_invalid_falls_back_to_default(monkeypatch, bad):
    monkeypatch.setenv("SINCOR_MAX_OPEN_TASKS", bad)
    assert max_open_tasks() == 200


def test_board_cap_enforcement_uses_env_value(engine_env, monkeypatch):
    """The create_task gate reads the env cap at call time."""
    from sincor2.a2a_inbound import get_fabric
    from sincor2.a2a_inbound_market import create_task

    fabric = get_fabric()
    with fabric.lock:
        for i in range(3):
            fabric.tasks[f"tsk_filler{i}"] = {
                "task_id": f"tsk_filler{i}", "state": "open"}
    monkeypatch.setenv("SINCOR_MAX_OPEN_TASKS", "3")
    with pytest.raises(OverflowError):
        create_task("deal-scoring", bounty_axm=1.0)
    # Raising the cap via env alone admits the next task.
    monkeypatch.setenv("SINCOR_MAX_OPEN_TASKS", "4")
    snap = create_task("deal-scoring", bounty_axm=1.0)
    assert snap["task_id"] in fabric.tasks


# ---------------------------------------------------------------------------
# 2. Multi-poster: SINCOR_ACTIVITY_POSTER_IDS
# ---------------------------------------------------------------------------

def test_poster_ids_default_is_single_historical_poster():
    assert activity_engine.poster_ids() == [activity_engine.POSTER_ID]


@pytest.mark.parametrize("raw", ["", "   ", ",", " , ,"])
def test_poster_ids_blank_falls_back_to_default(monkeypatch, raw):
    monkeypatch.setenv("SINCOR_ACTIVITY_POSTER_IDS", raw)
    assert activity_engine.poster_ids() == [activity_engine.POSTER_ID]


def test_poster_ids_parsing_strips_dedupes_preserves_order(monkeypatch):
    monkeypatch.setenv(
        "SINCOR_ACTIVITY_POSTER_IDS", " poster-b ,poster-a, poster-b ,,")
    assert activity_engine.poster_ids() == ["poster-b", "poster-a"]


def test_post_task_rotates_posters_round_robin(engine_env, monkeypatch):
    monkeypatch.setenv("SINCOR_ACTIVITY_POSTER_IDS", "poster-a,poster-b")
    from sincor2.a2a_inbound import get_fabric

    catalog = activity_engine.load_catalog()
    state = activity_engine.load_state()
    recs = [activity_engine.post_task(catalog[i], state) for i in range(4)]
    assert [r["poster_id"] for r in recs] == [
        "poster-a", "poster-b", "poster-a", "poster-b"]
    fabric = get_fabric()
    for rec in recs:
        assert fabric.tasks[rec["tsk_id"]]["poster_id"] == rec["poster_id"]
    # The rotation cursor is durable state, not a module global.
    assert state["poster_index"] == 4


def test_post_task_single_poster_default_unchanged(engine_env):
    catalog = activity_engine.load_catalog()
    state = activity_engine.load_state()
    rec = activity_engine.post_task(catalog[0], state)
    assert rec["poster_id"] == activity_engine.POSTER_ID
    from sincor2.a2a_inbound import get_fabric
    assert (get_fabric().tasks[rec["tsk_id"]]["poster_id"]
            == activity_engine.POSTER_ID)


def test_ensure_engine_poster_seeds_every_configured_poster(
        engine_env, monkeypatch):
    monkeypatch.setenv(
        "SINCOR_ACTIVITY_POSTER_IDS", "poster-a,poster-b")
    from sincor2.a2a_inbound import get_fabric

    assert activity_engine.ensure_engine_poster() is True
    fabric = get_fabric()
    for pid in ("poster-a", "poster-b"):
        assert fabric.agents[pid]["origin"] == "internal"
    # Idempotent.
    assert activity_engine.ensure_engine_poster() is True


def test_cohort_override_never_includes_any_poster(engine_env, monkeypatch):
    monkeypatch.setenv("SINCOR_ACTIVITY_POSTER_IDS", "poster-a,poster-b")
    monkeypatch.setenv(
        "SINCOR_ACTIVITY_COHORT_IDS", "poster-a, bidder-1, poster-b")
    assert activity_engine.resolve_cohort() == ["bidder-1"]


# ---------------------------------------------------------------------------
# 3. Capacity scales with poster count
# ---------------------------------------------------------------------------

def test_capacity_scales_linearly_with_posters(monkeypatch):
    monkeypatch.setenv("SINCOR_ACTIVITY_POST_CAPACITY_HEADROOM", "1")
    monkeypatch.delenv("SINCOR_ACTIVITY_POST_CAPACITY_PER_HOUR",
                       raising=False)
    from sincor2.axm_antigaming import max_pair_wins_per_window

    cap = max_pair_wins_per_window()
    single = activity_engine.settlement_capacity_per_hour(6)
    assert single == 6 * cap
    monkeypatch.setenv(
        "SINCOR_ACTIVITY_POSTER_IDS", "poster-a,poster-b,poster-c,poster-d")
    assert activity_engine.settlement_capacity_per_hour(6) == 4 * single
    # Explicit poster_count argument agrees with the env-derived figure.
    assert activity_engine.settlement_capacity_per_hour(
        6, poster_count=4) == 4 * single
    assert activity_engine.settlement_capacity_per_hour(
        6, poster_count=1) == single


def test_capacity_poster_scaling_still_derates_by_default(monkeypatch):
    monkeypatch.delenv("SINCOR_ACTIVITY_POST_CAPACITY_PER_HOUR",
                       raising=False)
    from sincor2.axm_antigaming import max_pair_wins_per_window

    cap = max_pair_wins_per_window()
    monkeypatch.setenv("SINCOR_ACTIVITY_POSTER_IDS", "poster-a,poster-b")
    assert activity_engine.settlement_capacity_per_hour(6) == int(
        6 * cap * 2 * 0.75)


def test_capacity_hour_override_beats_poster_scaling(monkeypatch):
    monkeypatch.setenv("SINCOR_ACTIVITY_POST_CAPACITY_PER_HOUR", "20")
    monkeypatch.setenv("SINCOR_ACTIVITY_POSTER_IDS", "poster-a,poster-b")
    assert activity_engine.settlement_capacity_per_hour(6) == 20


# ---------------------------------------------------------------------------
# 4. Cohort size: SINCOR_ACTIVITY_BIDDER_COUNT
# ---------------------------------------------------------------------------

def test_bidder_count_default_is_historical_six():
    assert activity_engine.bidder_count() == 6
    assert activity_engine.liveness_cohort() == activity_engine.LIVENESS_COHORT


def test_bidder_count_sizes_liveness_cohort(monkeypatch):
    monkeypatch.setenv("SINCOR_ACTIVITY_BIDDER_COUNT", "24")
    cohort = activity_engine.liveness_cohort()
    assert len(cohort) == 24
    assert cohort[:6] == activity_engine.LIVENESS_COHORT
    assert cohort[-1] == "sincor-liveness-24"
    monkeypatch.setenv("SINCOR_ACTIVITY_BIDDER_COUNT", "3")
    assert activity_engine.liveness_cohort() == [
        "sincor-liveness-01", "sincor-liveness-02", "sincor-liveness-03"]


def test_bidder_count_invalid_falls_back_to_six(monkeypatch):
    monkeypatch.setenv("SINCOR_ACTIVITY_BIDDER_COUNT", "lots")
    assert activity_engine.bidder_count() == 6


def test_resolve_cohort_engine_fallback_honours_bidder_count(
        engine_env, monkeypatch):
    """No liveness agents registered -> engine cohort of bidder_count."""
    monkeypatch.delenv("SINCOR_ACTIVITY_COHORT_IDS", raising=False)
    monkeypatch.setenv("SINCOR_ACTIVITY_BIDDER_COUNT", "3")
    assert activity_engine.resolve_cohort() == [
        "axm-engine-bidder-01", "axm-engine-bidder-02",
        "axm-engine-bidder-03"]

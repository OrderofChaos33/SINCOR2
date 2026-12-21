"""Tests for RETROTOA (src/sincor2/retro_toa.py + retro_toa_adapter.py).

The engine is exercised on the synthetic known-dynamics fixture from
sincor2.retro_toa_demo — the same fixture the UI ships with.  Includes the
calibration backtest harness: hold out a slice of tuples, synthesize plans
toward states that were actually reached, and measure the terminal hit
rate (reported by the suite).
"""

import json
from datetime import datetime, timedelta, timezone

import numpy as np
import pytest

from sincor2.retro_toa import GoalManifold, RetroTOAEngine, verify_plan
from sincor2.retro_toa_adapter import retro_plan
from sincor2 import retro_toa_demo as demo

START = "2026-12-22T09:00:00Z"
DUR = 900.0


@pytest.fixture(scope="module")
def engine():
    return demo.build_demo_engine()


@pytest.fixture(scope="module")
def lc_engine():
    return demo.build_demo_engine(kernel_mode="local_constant")


def _plan(engine, goal, **kw):
    kw.setdefault("start_time", START)
    kw.setdefault("step_duration_seconds", DUR)
    kw.setdefault("n_backward_paths", 192)
    return engine.synthesize_plan(
        demo.DEMO_X0, goal, demo.forward_step_fn, demo.candidate_actions_fn, **kw
    )


# ---------------------------------------------------------------------------
# Layer 1 — inverse kernel
# ---------------------------------------------------------------------------


def test_inverse_kernel_samples_real_predecessors(lc_engine):
    rng = np.random.default_rng(0)
    stored = {tuple(row) for row in lc_engine.X}
    for _ in range(25):
        x_prev, _u = lc_engine._inverse_nw_sample(np.array([0.3, -0.4]), rng)
        assert tuple(x_prev) in stored


def test_constraint_mask_never_sampled():
    X, U, Xn, ts = demo.generate_tuples(n=300, seed=3)
    forbidden = np.array([1.0, 1.0])

    def constraint(x, u):
        return not np.array_equal(np.asarray(u, dtype=np.float64), forbidden)

    eng = RetroTOAEngine(X, U, Xn, ts, constraint_fn=constraint, kernel_mode="local_constant")
    assert not eng.mask[[i for i in range(len(U)) if np.array_equal(U[i], forbidden)]].any()
    rng = np.random.default_rng(1)
    for _ in range(60):
        _x, u = eng._inverse_nw_sample(np.array([0.0, 0.0]), rng)
        assert not np.array_equal(u, forbidden)


def test_recency_decay_weights():
    X, U, Xn, _ = demo.generate_tuples(n=4, seed=5)
    ts = np.array([0.0, 10.0, 10.0, 10.0])
    eng = RetroTOAEngine(X, U, Xn, ts, decay_lambda=0.1)
    assert eng.recency_w[0] == pytest.approx(np.exp(-1.0))
    assert eng.recency_w[1] == pytest.approx(1.0)


# ---------------------------------------------------------------------------
# Layer 2 — backward field + h potential
# ---------------------------------------------------------------------------


def test_backward_field_shapes_and_terminal_floor(engine):
    goal = demo.make_demo_goal(4)
    clouds = engine.build_backward_field(goal, n_paths=96, seed=11)
    assert len(clouds) == 5
    for c in clouds:
        assert c.shape == (96, 2)
    assert np.all(clouds[4] >= goal.target_min - 1e-12)
    assert len(engine.last_field_ess_) == 5
    assert all(0.0 < e <= 1.0 for e in engine.last_field_ess_)


def test_h_potential_range_and_proximity(engine):
    goal = demo.make_demo_goal(4)
    clouds = engine.build_backward_field(goal, n_paths=96, seed=11)
    near = engine.h_potential(goal.target_mean, clouds[4])
    far = engine.h_potential(np.array([40.0, 40.0]), clouds[4])
    assert 0.0 <= far <= near <= 1.0
    assert near > 0.5


# ---------------------------------------------------------------------------
# Layer 3 — end-to-end synthesis
# ---------------------------------------------------------------------------


def test_end_to_end_reaches_goal(engine):
    goal = demo.make_demo_goal(4)
    result = _plan(engine, goal)
    assert result.status == "feasible"
    assert result.terminal["goal_met"] is True
    assert len(result.steps) == 4
    term = np.array(result.terminal["expected_terminal_state"])
    assert np.all(term >= goal.target_min)
    assert np.linalg.norm(term - goal.target_mean) < 0.35


def test_infeasible_goal_degrades_without_exception(engine):
    goal = GoalManifold(
        target_mean=np.array([50.0, 50.0]),
        target_min=np.array([49.0, 49.0]),
        horizon_steps=4,
    )
    result = _plan(engine, goal)
    assert result.status in ("degraded", "infeasible")
    assert result.binding_constraint is not None
    if result.status == "degraded":
        assert result.adjusted_goal is not None
    else:
        assert result.closest_achievable is not None
        assert result.steps == []


def test_beta_zero_vs_guided(engine):
    goal = demo.make_demo_goal(4)
    unguided = _plan(engine, goal, beta=0.0)
    guided = _plan(engine, goal, beta=1.5)
    assert guided.terminal["h_terminal"] >= unguided.terminal["h_terminal"] - 1e-9


def test_beam_search_at_least_as_good_as_greedy(engine):
    goal = demo.make_demo_goal(4)
    greedy = _plan(engine, goal, beam_width=1)
    beam = _plan(engine, goal, beam_width=16)
    g_h = greedy.steps[-1]["goal_likelihood"]
    b_h = beam.steps[-1]["goal_likelihood"]
    assert b_h >= g_h - 1e-9


# ---------------------------------------------------------------------------
# Guaranteed output contract
# ---------------------------------------------------------------------------


def test_determinism_byte_identical_json(engine):
    goal = demo.make_demo_goal(4)
    r1 = _plan(engine, goal)
    r2 = _plan(engine, goal)
    assert r1.to_json() == r2.to_json()
    json.loads(r1.to_json())  # serializes cleanly


def test_timestamp_arithmetic_exact(engine):
    goal = demo.make_demo_goal(4)
    result = _plan(engine, goal)
    start = datetime(2026, 12, 22, 9, 0, 0, tzinfo=timezone.utc)
    for rec in result.steps:
        expected = (start + timedelta(seconds=DUR * rec["step"])).isoformat().replace(
            "+00:00", "Z"
        )
        assert rec["timestamp"] == expected


def test_plan_verifier_passes_genuine_and_flags_tampering(engine):
    goal = demo.make_demo_goal(4)
    result = _plan(engine, goal)
    verdict = verify_plan(result, engine, demo.forward_step_fn)
    assert verdict["ok"] is True
    assert all(s["ok"] for s in verdict["steps"])

    tampered = result.to_dict()
    tampered["steps"][1]["timestamp"] = "2026-12-22T09:00:01Z"
    verdict2 = verify_plan(tampered, engine, demo.forward_step_fn)
    assert verdict2["ok"] is False
    assert verdict2["steps"][1]["ok"] is False
    assert verdict2["steps"][1]["checks"]["timestamp_exact"] is False

    tampered3 = result.to_dict()
    tampered3["steps"][0]["action"] = [0.0, 0.0]
    verdict3 = verify_plan(tampered3, engine, demo.forward_step_fn)
    assert verdict3["ok"] is False
    assert verdict3["steps"][0]["ok"] is False


# ---------------------------------------------------------------------------
# Accuracy package: CV bandwidth, adaptive bandwidth, projection
# ---------------------------------------------------------------------------


def test_cv_bandwidth_selection():
    X, U, Xn, ts = demo.generate_tuples(n=140, seed=9)
    eng = RetroTOAEngine(X, U, Xn, ts, bandwidth_mode="cv")
    assert eng.bandwidth_report["method"] == "cv"
    assert eng.bandwidth_report["scale"] in (0.5, 0.75, 1.0, 1.5, 2.0)
    assert "cv_mse_by_scale" in eng.bandwidth_report
    assert np.all(eng.h_x > 0)


def test_local_linear_mode_also_synthesizes():
    """Local-linear is opt-in (local-constant is the documented default after
    the unclipped slope fit destabilized the field); with trust-region
    clipping it must still synthesize a sane plan on the fixture."""
    eng = demo.build_demo_engine(kernel_mode="local_linear")
    goal = demo.make_demo_goal(4)
    result = _plan(eng, goal)
    assert result.status in ("feasible", "degraded")
    term = np.array(result.terminal["expected_terminal_state"])
    # One action-grid step (1.0) of slack: the clipped local-linear field is
    # visibly noisier than local-constant on this fixture — the point of the
    # test is that it no longer collapses, not that it wins.
    assert np.linalg.norm(term - goal.target_mean) < 1.1


def test_adaptive_bandwidth_engine_works():
    eng = demo.build_demo_engine(bandwidth_mode="adaptive")
    goal = demo.make_demo_goal(3)
    clouds = eng.build_backward_field(goal, n_paths=64, seed=5)
    h = eng.h_potential(goal.target_mean, clouds[3])
    assert 0.0 <= h <= 1.0


def test_projection_hook():
    eng = demo.build_demo_engine(projection=lambda x: np.asarray(x)[..., :1] * 2.0)
    assert eng.D_lat == 1
    clouds = eng.build_backward_field(demo.make_demo_goal(2), n_paths=48, seed=5)
    assert clouds[0].shape == (48, 1)


# ---------------------------------------------------------------------------
# Calibration backtest harness
# ---------------------------------------------------------------------------


def test_calibration_backtest_hit_rate(capsys):
    X, U, Xn, ts = demo.generate_tuples(n=600, seed=21)
    split = 480
    eng = RetroTOAEngine(X[:split], U[:split], Xn[:split], ts[:split])
    trials, hits, tol = 8, 0, 0.35
    for i in range(split, split + trials):
        goal = GoalManifold(
            target_mean=Xn[i], target_min=Xn[i] - 0.15, horizon_steps=1
        )
        r = eng.synthesize_plan(
            X[i],
            goal,
            demo.forward_step_fn,
            demo.candidate_actions_fn,
            start_time=START,
            step_duration_seconds=DUR,
            n_backward_paths=128,
            seed=3,
        )
        term = np.array(r.terminal["expected_terminal_state"])
        if np.linalg.norm(term - Xn[i]) <= tol:
            hits += 1
    rate = hits / trials
    with capsys.disabled():
        print(f"\nCALIBRATION BACKTEST: hit rate {hits}/{trials} = {rate:.3f} (tol {tol})")
    assert rate >= 0.5


# ---------------------------------------------------------------------------
# Adapter hard gates
# ---------------------------------------------------------------------------


def test_adapter_refuses_hard_gates(engine):
    goal = demo.make_demo_goal(2)
    for text in ("deploy the plan", "merge this branch", "legal review of payout",
                 "move funds to treasury", "production rollout", "private key rotation"):
        out = retro_plan(
            "req-x", text, engine, demo.DEMO_X0, goal,
            demo.forward_step_fn, demo.candidate_actions_fn,
            start_time=START, step_duration_seconds=DUR,
        )
        assert out["action"] == "refused", text
        assert out["plan"] is None


def test_adapter_plans_clean_request(engine):
    goal = demo.make_demo_goal(2)
    out = retro_plan(
        "req-ok", "synthesize a route to the demo goal", engine, demo.DEMO_X0, goal,
        demo.forward_step_fn, demo.candidate_actions_fn,
        start_time=START, step_duration_seconds=DUR, n_backward_paths=96,
    )
    assert out["action"] == "plan"
    assert out["plan"]["status"] in ("feasible", "degraded")

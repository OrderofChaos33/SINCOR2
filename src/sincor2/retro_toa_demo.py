"""Built-in demo dataset for RETROTOA — the synthetic fixture from the tests.

INTERNAL ONLY.  A 2-D state, known-dynamics problem
``x' = x + A @ u`` with a discrete action grid, used so the RetroTOA UI
(tools/retrotoa_ui) produces a real plan the moment it opens, before any
production data is wired.  The test suite uses the same fixture.
"""

from __future__ import annotations

from typing import Callable, List, Tuple

import numpy as np

from sincor2.retro_toa import GoalManifold, RetroTOAEngine

A_MATRIX = np.array([[1.0, 0.2], [0.0, 1.0]])
ACTION_VALUES = (-1.0, -0.5, 0.0, 0.5, 1.0)
ACTION_SET = [np.array([a, b]) for a in ACTION_VALUES for b in ACTION_VALUES]
DEMO_X0 = np.array([0.0, 0.0])
NOISE_STD = 0.02


def forward_step_fn(x: np.ndarray, u: np.ndarray) -> np.ndarray:
    return np.asarray(x, dtype=np.float64) + A_MATRIX @ np.asarray(u, dtype=np.float64)


def candidate_actions_fn(x: np.ndarray) -> List[np.ndarray]:
    return [u.copy() for u in ACTION_SET]


def generate_tuples(
    n: int = 900, seed: int = 7
) -> Tuple[np.ndarray, np.ndarray, np.ndarray, np.ndarray]:
    """Simulated transition tuples from the true dynamics (+ small noise).

    States are drawn over +/-3.5 so the demo goal (reachable terminal
    state [3.9, 2.0] under the true dynamics) sits INSIDE the historical
    next-state support — a goal outside the data support correctly
    degrades, which is exercised by the infeasible-goal test instead.
    """
    rng = np.random.default_rng(seed)
    X = rng.uniform(-3.5, 3.5, size=(n, 2))
    idx = rng.integers(0, len(ACTION_SET), size=n)
    U = np.array([ACTION_SET[i] for i in idx])
    Xn = np.array([forward_step_fn(X[i], U[i]) for i in range(n)])
    Xn = Xn + rng.normal(0.0, NOISE_STD, size=Xn.shape)
    ts = np.arange(n, dtype=np.float64)
    return X, U, Xn, ts


def build_demo_engine(**engine_kwargs) -> RetroTOAEngine:
    X, U, Xn, ts = generate_tuples()
    return RetroTOAEngine(X, U, Xn, ts, **engine_kwargs)


def make_demo_goal(horizon: int = 4) -> GoalManifold:
    """A goal exactly reachable from DEMO_X0 by a known action sequence."""
    seq = [
        np.array([1.0, 0.5]),
        np.array([1.0, 0.5]),
        np.array([0.5, 1.0]),
        np.array([1.0, 0.0]),
    ][:horizon]
    state = DEMO_X0.copy()
    for u in seq:
        state = forward_step_fn(state, u)
    return GoalManifold(
        target_mean=state.copy(),
        target_min=state - 0.05,
        horizon_steps=horizon,
    )


def dynamics() -> Tuple[Callable, Callable]:
    return forward_step_fn, candidate_actions_fn

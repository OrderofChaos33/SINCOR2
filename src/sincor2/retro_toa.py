"""RETROTOA — backward, goal-conditioned action synthesis for SINCOR2.

RETROTOA is a NEW, SEPARATE engine alongside the forward TOA
(:mod:`sincor2.toa_decide`).  The forward TOA is untouched and stays in
service; the two engines coexist (founder directive, 2026-12-21).

Where forward TOA samples trajectories forward from ``x_0`` and collapses
suboptimal paths, RETROTOA anchors on a Target Goal Manifold

    G = { x_T : x_T >= target_min }   (anchored at ``target_mean``)

and solves for the Maximum A Posteriori (MAP) action sequence bridging the
actual current state ``x_0`` to ``G``:

* Layer 1 — an Inverse Nadaraya-Watson (NW) transition kernel
  ``p(x_t, u_t | x_{t+1})`` over historical/simulated tuples
  ``(x_i, u_i, x'_i)`` with recency weights ``exp(-lambda (t_max - t_i))``,
  an anisotropic (per-dimension) Gaussian bandwidth, and a hard constraint
  mask applied *inside* the kernel before normalization.
* Layer 2 — Backward Monte Carlo: ``M`` walkers seeded at the goal manifold
  are stepped backward through the inverse kernel, producing waypoint
  clouds ``B_0 .. B_T``.  The feasibility potential
  ``h_t(x) = P(x_T in G | x_t)`` is the NW kernel density of ``B_t`` at
  ``x``.  Walker degeneracy is controlled with an effective-sample-size
  (ESS) check per backward step (resample + rejuvenate when ESS < M/2).
* Layer 3 — a Forward-Backward Bridge: candidate actions from the actual
  ``x_0`` are tilted by Doob's h-transform (score increment
  ``beta * log h_{t+1}(x_{t+1})``; beta=0 unguided, beta=1 exact Bayesian
  conditioning, beta>1 aggressive) and collapsed with beam search across
  the forward cone ∩ backward clouds.

Accuracy package (founder order, 2026-12-21)
--------------------------------------------
* Data-driven bandwidth: leave-one-out cross-validation over a scale grid,
  minimizing forward-prediction MSE, offered alongside the Silverman
  default (``bandwidth_mode="cv"``); the chosen values are reported in
  every plan manifest.
* Local-linear kernel correction (opt-in): NW local-constant estimates
  are worst exactly at boundaries — and goal regions are boundaries — so
  ``kernel_mode="local_linear"`` adjusts sampled predecessors by a
  ridge-regularized local-linear slope fit at the query point, with the
  adjustment trust-region-clipped to ``2 * ||h_x||``.  On the shipped
  fixture the unclipped slope fit destabilized the backward field at
  boundary queries (slope extrapolation collapsed the clouds), so the
  DEFAULT is ``"local_constant"`` per the founder accuracy directive:
  keep local-constant as the default when local-linear destabilizes, and
  document the choice — this is that documentation.  Local-linear remains
  available and covered by tests.
* ESS walker-degeneracy control (above), log-sum-exp weight
  normalization throughout, and per-step confidence grounded in both
  ``h`` and the slice ESS.
* Determinism: fixed-seed RNG everywhere, no wall-clock reads, sorted
  tie-breaking.  The same (data, goal, params, seed) produces a
  byte-identical plan JSON.

Guaranteed output contract
--------------------------
:meth:`RetroTOAEngine.synthesize_plan` ALWAYS returns a typed
:class:`PlanResult` — a feasible plan, a degraded plan (adjusted goal +
named binding constraint), or an explicit infeasibility verdict with the
closest achievable point.  It never raises for infeasibility and never
returns ``None`` or a silent partial plan.  Timestamps are exact
arithmetic: the caller supplies ``start_time`` (ISO 8601) and
``step_duration_seconds``; step ``t`` is stamped
``start_time + t * step_duration_seconds``, computed arithmetically,
never read from a clock.  :func:`verify_plan` re-checks a serialized plan
step by step (timestamps, constraint satisfaction, forward replay,
h recomputation) so any auditor can ensure step and timeline exactly.

Safety
------
This module is a pure math engine: it never touches the money path, auth,
ledgers, contracts, keys, or production.  Hard-gate refusals (treasury /
funds, merges, deploys, legal, private keys, production) live ONLY in the
decision-facing adapter, :mod:`sincor2.retro_toa_adapter`.  RETROTOA
synthesizes plans; it never authorizes.
"""

from __future__ import annotations

import hashlib
import json
import warnings
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Callable, List, Optional, Sequence, Tuple

import numpy as np

_EPS = 1e-12
#: h below this at the start state (or of the goal against the forward
#: terminal cloud) declares the goal outside the reachable cone.
INFEASIBILITY_H = 1e-4


# ---------------------------------------------------------------------------
# Small numeric helpers
# ---------------------------------------------------------------------------


def _logsumexp(a: np.ndarray) -> float:
    m = float(np.max(a))
    if not np.isfinite(m):
        return m
    return m + float(np.log(np.sum(np.exp(a - m))))


def _parse_iso(ts: str) -> datetime:
    text = ts.strip()
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    dt = datetime.fromisoformat(text)
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt


def _iso(dt: datetime) -> str:
    return dt.astimezone(timezone.utc).isoformat().replace("+00:00", "Z")


# ---------------------------------------------------------------------------
# Spec dataclasses
# ---------------------------------------------------------------------------


@dataclass
class GoalManifold:
    """Target Goal Manifold G = {x_T : x_T >= target_min}, anchored at target_mean."""

    target_mean: np.ndarray  # Desired terminal state x_T*
    target_min: np.ndarray  # Hard lower bounds to "meet or exceed"
    horizon_steps: int  # T
    exceed_margin: float = 0.05  # Bias above target_min when seeding walkers

    def __post_init__(self) -> None:
        self.target_mean = np.asarray(self.target_mean, dtype=np.float64)
        self.target_min = np.asarray(self.target_min, dtype=np.float64)

    def to_dict(self) -> dict:
        return {
            "target_mean": self.target_mean.tolist(),
            "target_min": self.target_min.tolist(),
            "horizon_steps": int(self.horizon_steps),
            "exceed_margin": float(self.exceed_margin),
        }

    @classmethod
    def from_dict(cls, d: dict) -> "GoalManifold":
        return cls(
            target_mean=np.asarray(d["target_mean"], dtype=np.float64),
            target_min=np.asarray(d["target_min"], dtype=np.float64),
            horizon_steps=int(d["horizon_steps"]),
            exceed_margin=float(d.get("exceed_margin", 0.05)),
        )


@dataclass
class ActionStep:
    """One step of a synthesized plan (spec shape)."""

    step: int
    action: np.ndarray  # u_t*
    expected_state: np.ndarray  # E[x_{t+1}]
    goal_likelihood: float  # h_{t+1}(x_{t+1}) in [0, 1]
    binding_constraint: Optional[str] = None


@dataclass
class PlanResult:
    """Typed, always-returned result of :meth:`RetroTOAEngine.synthesize_plan`.

    ``status`` is one of ``"feasible"``, ``"degraded"`` (plan reaches an
    adjusted, Pareto-closest goal; ``adjusted_goal`` and
    ``binding_constraint`` say exactly what moved and why), or
    ``"infeasible"`` (no plan exists under the constraints;
    ``closest_achievable`` carries the best reachable terminal point and
    ``steps`` is empty — an explicit verdict, never a silent partial plan).
    """

    plan_id: str
    status: str
    seed: int
    input_hash: str
    params: dict
    goal: dict  # the goal as requested
    initial_state: List[float]
    steps: List[dict]  # per-step records, see synthesize_plan
    terminal: dict  # expected terminal state, target, goal_met, h_terminal
    adjusted_goal: Optional[dict] = None
    binding_constraint: Optional[str] = None
    closest_achievable: Optional[List[float]] = None

    def to_dict(self) -> dict:
        return {
            "plan_id": self.plan_id,
            "status": self.status,
            "seed": self.seed,
            "input_hash": self.input_hash,
            "params": self.params,
            "goal": self.goal,
            "initial_state": self.initial_state,
            "steps": self.steps,
            "terminal": self.terminal,
            "adjusted_goal": self.adjusted_goal,
            "binding_constraint": self.binding_constraint,
            "closest_achievable": self.closest_achievable,
        }

    def to_json(self) -> str:
        """Deterministic JSON: sorted keys; identical inputs -> identical bytes."""
        return json.dumps(self.to_dict(), sort_keys=True)

    @classmethod
    def from_dict(cls, d: dict) -> "PlanResult":
        return cls(
            plan_id=d["plan_id"],
            status=d["status"],
            seed=int(d["seed"]),
            input_hash=d["input_hash"],
            params=d["params"],
            goal=d["goal"],
            initial_state=list(d["initial_state"]),
            steps=list(d["steps"]),
            terminal=d["terminal"],
            adjusted_goal=d.get("adjusted_goal"),
            binding_constraint=d.get("binding_constraint"),
            closest_achievable=d.get("closest_achievable"),
        )


# ---------------------------------------------------------------------------
# Engine
# ---------------------------------------------------------------------------


class RetroTOAEngine:
    """Backward goal-conditioned action synthesis over transition tuples.

    Parameters
    ----------
    states, actions, next_states:
        Historical/simulated tuples ``(x_i, u_i, x'_i)``, shapes
        ``(N, D_x)``, ``(N, D_u)``, ``(N, D_x)``.
    timestamps:
        Tuple times, shape ``(N,)``; recency weights are
        ``exp(-decay_lambda * (t_max - t_i))``.
    bandwidth_x:
        Anisotropic per-dimension bandwidth in (projected) state space.
        ``None`` -> Silverman rule per dimension, optionally rescaled by
        cross-validation (``bandwidth_mode="cv"``).
    constraint_fn:
        ``constraint_fn(x, u) -> bool`` hard runtime invariant.  Samples
        failing it are masked inside the kernel before normalization and
        candidate actions failing it are pruned in the bridge.
    projection:
        Optional callable mapping raw states to a low-dimensional latent
        space (distances are computed there).  Default identity; a
        warning is issued above 10 raw dimensions without one.
    bandwidth_mode:
        ``"silverman"`` (default), ``"cv"`` (leave-one-out CV scale
        selection), or ``"adaptive"`` (k-NN per-query scaling,
        ``k = sqrt(N)`` by default).
    kernel_mode:
        ``"local_constant"`` (default; plain NW — see the module docstring
        for why it is the default) or ``"local_linear"``
        (boundary-bias-corrected, trust-region-clipped).
    """

    def __init__(
        self,
        states: np.ndarray,
        actions: np.ndarray,
        next_states: np.ndarray,
        timestamps: np.ndarray,
        bandwidth_x: Optional[np.ndarray] = None,
        decay_lambda: float = 0.01,
        constraint_fn: Optional[Callable[[np.ndarray, np.ndarray], bool]] = None,
        projection: Optional[Callable[[np.ndarray], np.ndarray]] = None,
        bandwidth_mode: str = "silverman",
        kernel_mode: str = "local_constant",
        adaptive_k: Optional[int] = None,
    ):
        self.X_raw = np.asarray(states, dtype=np.float64)
        self.U = np.asarray(actions, dtype=np.float64)
        self.Xn_raw = np.asarray(next_states, dtype=np.float64)
        self.timestamps = np.asarray(timestamps, dtype=np.float64)
        if self.X_raw.ndim != 2 or self.Xn_raw.shape != self.X_raw.shape:
            raise ValueError("states/next_states must be (N, D_x) with equal shapes")
        if self.U.shape[0] != self.X_raw.shape[0] or self.timestamps.shape[0] != self.X_raw.shape[0]:
            raise ValueError("actions/timestamps must have N rows matching states")
        self.N, self.D_x = self.X_raw.shape
        self.decay_lambda = float(decay_lambda)
        self.constraint_fn = constraint_fn
        self.kernel_mode = kernel_mode
        self.bandwidth_mode = bandwidth_mode

        # --- latent projection (distances live in projected space) ---
        self._projection = projection
        if self.D_x > 10 and projection is None:
            warnings.warn(
                f"RetroTOA: {self.D_x} raw state dimensions with no latent "
                "projection — NW kernels degrade above ~8-10 dims; pass a "
                "projection callable.",
                stacklevel=2,
            )
        self.X = self._project(self.X_raw)
        self.Xn = self._project(self.Xn_raw)
        self.D_lat = self.X.shape[1]

        # --- recency weights ---
        t_max = float(self.timestamps.max()) if self.N else 0.0
        self.recency_w = np.exp(-self.decay_lambda * (t_max - self.timestamps))
        self._log_recency = np.log(np.maximum(self.recency_w, _EPS))

        # --- hard constraint mask over stored tuples (Layer 1) ---
        if constraint_fn is not None:
            self.mask = np.array(
                [bool(constraint_fn(self.X_raw[i], self.U[i])) for i in range(self.N)],
                dtype=bool,
            )
        else:
            self.mask = np.ones(self.N, dtype=bool)

        # --- bandwidth ---
        silverman = self._silverman_bandwidth()
        self.bandwidth_report: dict = {"method": bandwidth_mode, "silverman": silverman.tolist()}
        if bandwidth_x is not None:
            self.h_x = np.asarray(bandwidth_x, dtype=np.float64)
            self.bandwidth_report["method"] = "explicit"
            self.bandwidth_report["scale"] = None
        elif bandwidth_mode == "cv":
            scale, cv_table = self._cv_bandwidth_scale(silverman)
            self.h_x = silverman * scale
            self.bandwidth_report["scale"] = scale
            self.bandwidth_report["cv_mse_by_scale"] = cv_table
        else:
            self.h_x = silverman
            self.bandwidth_report["scale"] = 1.0
        if np.any(self.h_x <= 0):
            raise ValueError("bandwidth_x entries must be positive")
        self.bandwidth_report["bandwidth"] = self.h_x.tolist()

        # --- adaptive k-NN reference scale ---
        self.adaptive_k = (
            int(adaptive_k) if adaptive_k is not None else max(1, int(round(np.sqrt(self.N))))
        )
        self._knn_ref: Optional[float] = None
        if bandwidth_mode == "adaptive":
            self._knn_ref = self._knn_reference()

        # --- input hash (plan provenance) ---
        h = hashlib.sha256()
        for arr in (self.X_raw, self.U, self.Xn_raw, self.timestamps):
            h.update(np.ascontiguousarray(arr, dtype=np.float64).tobytes())
            h.update(str(arr.shape).encode("utf-8"))
        self.input_hash = h.hexdigest()

        # ESS fractions from the most recent backward field (diagnostics).
        self.last_field_ess_: List[float] = []

    # ------------------------------------------------------------------
    # Projection / distances
    # ------------------------------------------------------------------

    def _project(self, x: np.ndarray) -> np.ndarray:
        x = np.asarray(x, dtype=np.float64)
        if self._projection is None:
            return x
        return np.asarray(self._projection(x), dtype=np.float64)

    def _sq_dist(self, A: np.ndarray, b: np.ndarray, h: np.ndarray) -> np.ndarray:
        diff = (A - b) / h
        return np.sum(diff * diff, axis=1)

    def _silverman_bandwidth(self) -> np.ndarray:
        d = self.D_lat
        n = max(self.N, 2)
        sigma = np.std(self.Xn, axis=0)
        q75, q25 = np.percentile(self.Xn, [75, 25], axis=0)
        iqr_sigma = (q75 - q25) / 1.34
        robust = np.where(iqr_sigma > 0, np.minimum(sigma, iqr_sigma), sigma)
        robust = np.where(robust > 0, robust, 1.0)
        factor = (4.0 / (d + 2.0)) ** (1.0 / (d + 4.0)) * n ** (-1.0 / (d + 4.0))
        return robust * factor

    def _knn_reference(self) -> float:
        """Median k-th-NN distance in next-state space (adaptive reference)."""
        rng = np.random.default_rng(0)
        idx = rng.choice(self.N, size=min(self.N, 64), replace=False)
        dists = []
        for i in idx:
            d = np.sqrt(self._sq_dist(self.Xn, self.Xn[i], self.h_x))
            d = np.sort(d)
            k = min(self.adaptive_k, self.N - 1)
            dists.append(d[k] if len(d) > k else d[-1])
        return float(np.median(dists)) if dists else 1.0

    def _effective_bandwidth(self, query_lat: np.ndarray, pool: np.ndarray) -> np.ndarray:
        """Per-query bandwidth; adaptive mode scales by local sparsity."""
        if self.bandwidth_mode != "adaptive" or self._knn_ref is None:
            return self.h_x
        d = np.sqrt(self._sq_dist(pool, query_lat, self.h_x))
        d = np.sort(d)
        k = min(self.adaptive_k, len(d) - 1)
        local = d[k] if len(d) > k else (d[-1] if len(d) else 1.0)
        scale = max(1.0, local / max(self._knn_ref, _EPS))
        return self.h_x * scale

    # ------------------------------------------------------------------
    # Cross-validated bandwidth (accuracy package item 1)
    # ------------------------------------------------------------------

    def _cv_bandwidth_scale(
        self, base_h: np.ndarray, scales: Sequence[float] = (0.5, 0.75, 1.0, 1.5, 2.0)
    ) -> Tuple[float, dict]:
        """Leave-one-out CV: pick the scale minimizing forward NW MSE.

        Predicts each ``x'_i`` from ``(x_j, u_j), j != i`` with a joint
        (state, action) kernel; deterministic and cached on the engine.
        """
        sx = np.std(self.X_raw, axis=0)
        sx = np.where(sx > 0, sx, 1.0)
        su = np.std(self.U, axis=0)
        su = np.where(su > 0, su, 1.0)
        Z = np.concatenate([self.X_raw / sx, self.U / su], axis=1)
        base_z = float(np.mean(base_h)) / float(np.mean(sx)) if np.mean(sx) else 1.0
        base_z = max(base_z, 1e-3)
        table: dict = {}
        best_scale, best_mse = 1.0, np.inf
        for s in scales:
            hz = base_z * s
            diff = (Z[:, None, :] - Z[None, :, :]) / hz
            sq = np.sum(diff * diff, axis=2)
            logw = -0.5 * sq + self._log_recency[None, :]
            np.fill_diagonal(logw, -np.inf)  # leave-one-out
            m = logw.max(axis=1, keepdims=True)
            w = np.exp(logw - m)
            w = w * self.mask[None, :]
            denom = w.sum(axis=1, keepdims=True)
            pred = (w @ self.Xn_raw) / np.maximum(denom, _EPS)
            mse = float(np.mean((pred - self.Xn_raw) ** 2))
            table[str(s)] = mse
            if mse < best_mse:
                best_mse, best_scale = mse, float(s)
        return best_scale, table

    # ------------------------------------------------------------------
    # Layer 1 — Inverse NW kernel
    # ------------------------------------------------------------------

    def _inverse_log_weights(self, x_next_lat: np.ndarray) -> np.ndarray:
        """Log weights of p(x_t, u_t | x_{t+1}) over stored tuples.

        Masked (constraint-violating) tuples get -inf BEFORE normalization —
        the hard constraint mask lives inside the kernel, per spec Layer 1.
        """
        h = self._effective_bandwidth(x_next_lat, self.Xn)
        sq = self._sq_dist(self.Xn, x_next_lat, h)
        logw = -0.5 * sq + self._log_recency
        logw = np.where(self.mask, logw, -np.inf)
        return logw

    def _local_linear_slope(self, x_next_lat: np.ndarray, logw: np.ndarray) -> np.ndarray:
        """Ridge-regularized local-linear slope B at the query (projected space).

        Fits ``X ~= a + (Xn - query) @ B`` with kernel weights; returns B
        (D_lat x D_lat).  Falls back to zeros (local-constant) on any
        numerical failure.
        """
        w = np.exp(logw - _logsumexp(logw))
        D = self.Xn - x_next_lat  # (N, D_lat)
        WD = D * w[:, None]
        gram = D.T @ WD
        ridge = 1e-6 * max(float(np.trace(gram)) / max(self.D_lat, 1), 1.0)
        try:
            B = np.linalg.solve(gram + ridge * np.eye(self.D_lat), WD.T @ self.X)
        except np.linalg.LinAlgError:
            return np.zeros((self.D_lat, self.D_lat))
        return B

    def _apply_local_linear(
        self, q: np.ndarray, idx: int, x_prev: np.ndarray, logw: np.ndarray
    ) -> np.ndarray:
        """Local-linear adjustment of a sampled predecessor, trust-region-clipped.

        The raw slope extrapolation is unstable at boundary queries (it
        collapsed the backward field on the shipped fixture), so the
        adjustment vector is clipped to ``2 * ||h_x||``.
        """
        B = self._local_linear_slope(q, logw)
        adj = (q - self.Xn[idx]) @ B
        limit = 2.0 * float(np.linalg.norm(self.h_x))
        nrm = float(np.linalg.norm(adj))
        if nrm > limit and nrm > 0:
            adj = adj * (limit / nrm)
        return x_prev + adj

    def _inverse_nw_sample(
        self, x_next: np.ndarray, rng: np.random.Generator
    ) -> Tuple[np.ndarray, np.ndarray]:
        """Sample a historically valid (x_t, u_t) predecessor given target x_{t+1}.

        ``x_next`` is a RAW state; the returned predecessor state is in
        projected (latent) space — the space the backward clouds live in —
        and the returned action is the raw stored ``u_i``.
        """
        q = self._project(np.asarray(x_next, dtype=np.float64))
        logw = self._inverse_log_weights(q)
        total = _logsumexp(logw)
        sq = self._sq_dist(self.Xn, q, self._effective_bandwidth(q, self.Xn))
        if not np.isfinite(total) or total < np.log(1e-12):
            # Out-of-distribution target: nearest unmasked neighbor.
            cand = np.where(self.mask, sq, np.inf)
            idx = int(np.argmin(cand)) if np.isfinite(cand).any() else int(np.argmin(sq))
            return self.X[idx].copy(), self.U[idx].copy()
        probs = np.exp(logw - total)
        probs = probs / probs.sum()
        idx = int(rng.choice(self.N, p=probs))
        x_prev = self.X[idx].copy()
        if self.kernel_mode == "local_linear":
            x_prev = self._apply_local_linear(q, idx, x_prev, logw)
        return x_prev, self.U[idx].copy()

    def _inverse_kernel_mass(self, x_next_lat: np.ndarray) -> float:
        """Total unnormalized kernel mass at a projected query (ESS input)."""
        return float(np.exp(_logsumexp(self._inverse_log_weights(x_next_lat))))

    # ------------------------------------------------------------------
    # Layer 2 — Backward Monte Carlo field + h potential
    # ------------------------------------------------------------------

    def build_backward_field(
        self, goal: GoalManifold, n_paths: int = 512, seed: int = 42
    ) -> List[np.ndarray]:
        """Generate backward waypoint clouds B_0 .. B_T (projected space).

        Walkers are seeded at/above the goal, stepped backward through the
        inverse NW kernel, and degeneracy-controlled: when a slice's
        effective sample size (from per-walker kernel masses) falls below
        M/2, walkers are resampled by importance and rejuvenated with
        small bandwidth-scaled jitter.  Per-slice ESS fractions are kept
        on ``self.last_field_ess_`` (index t, fraction of M).
        """
        rng = np.random.default_rng(seed)
        T = int(goal.horizon_steps)
        M = int(n_paths)
        anchor = self._project(goal.target_mean) * (1.0 + float(goal.exceed_margin))
        noise = rng.normal(0.0, self.h_x * 0.5, size=(M, self.D_lat))
        walkers = np.maximum(anchor + noise, self._project(goal.target_min))

        clouds: List[Optional[np.ndarray]] = [None] * (T + 1)
        clouds[T] = walkers.copy()
        ess: List[float] = [1.0] * (T + 1)
        for t in range(T - 1, -1, -1):
            prev = np.empty_like(walkers)
            masses = np.empty(M)
            for m in range(M):
                masses[m] = self._inverse_kernel_mass(walkers[m])
                prev[m], _u = self._inverse_nw_sample_latent(walkers[m], rng)
            w = masses / max(float(masses.sum()), _EPS)
            ess_val = 1.0 / float(np.sum(w * w)) if np.sum(w * w) > 0 else float(M)
            ess[t] = ess_val / M
            if ess_val < M / 2.0:
                idx = rng.choice(M, size=M, p=w / w.sum())
                prev = prev[idx]
                prev = prev + rng.normal(0.0, 0.25 * self.h_x, size=prev.shape)
            clouds[t] = prev
            walkers = prev
        self.last_field_ess_ = ess
        return [c for c in clouds]  # type: ignore[return-value]

    def _inverse_nw_sample_latent(
        self, q: np.ndarray, rng: np.random.Generator
    ) -> Tuple[np.ndarray, np.ndarray]:
        """Inverse-kernel sample with an already-projected query point."""
        logw = self._inverse_log_weights(q)
        total = _logsumexp(logw)
        if not np.isfinite(total) or total < np.log(1e-12):
            sq = self._sq_dist(self.Xn, q, self._effective_bandwidth(q, self.Xn))
            cand = np.where(self.mask, sq, np.inf)
            idx = int(np.argmin(cand)) if np.isfinite(cand).any() else int(np.argmin(sq))
            return self.X[idx].copy(), self.U[idx].copy()
        probs = np.exp(logw - total)
        probs = probs / probs.sum()
        idx = int(rng.choice(self.N, p=probs))
        x_prev = self.X[idx].copy()
        if self.kernel_mode == "local_linear":
            x_prev = self._apply_local_linear(q, idx, x_prev, logw)
        return x_prev, self.U[idx].copy()

    def h_potential(self, x: np.ndarray, cloud_t: np.ndarray) -> float:
        """h_t(x): NW kernel density of cloud B_t at raw state x, in [0, 1]."""
        q = self._project(np.asarray(x, dtype=np.float64))
        return self._density_latent(q, np.asarray(cloud_t, dtype=np.float64))

    def _density_latent(self, q: np.ndarray, cloud: np.ndarray) -> float:
        if cloud.shape[0] == 0:
            return 0.0
        h = self._effective_bandwidth(q, cloud)
        sq = self._sq_dist(cloud, q, h)
        return float(np.mean(np.exp(-0.5 * sq)))

    # ------------------------------------------------------------------
    # Layer 3 — Forward-backward bridge, Doob h-transform, beam collapse
    # ------------------------------------------------------------------

    def _forward_terminal_cloud(
        self,
        x0: np.ndarray,
        goal: GoalManifold,
        forward_step_fn: Callable[[np.ndarray, np.ndarray], np.ndarray],
        candidate_actions_fn: Callable[[np.ndarray], List[np.ndarray]],
        n_paths: int,
        rng: np.random.Generator,
    ) -> Tuple[np.ndarray, np.ndarray]:
        """Random-policy forward rollouts from x0; returns (raw, projected) F_T."""
        T = int(goal.horizon_steps)
        raw = np.empty((int(n_paths), self.D_x))
        for m in range(int(n_paths)):
            state = np.asarray(x0, dtype=np.float64).copy()
            for _t in range(T):
                cands = candidate_actions_fn(state)
                if not cands:
                    break
                u = np.asarray(cands[int(rng.integers(len(cands)))], dtype=np.float64)
                if self.constraint_fn is not None and not self.constraint_fn(state, u):
                    continue
                state = np.asarray(forward_step_fn(state, u), dtype=np.float64)
            raw[m] = state
        return raw, self._project(raw)

    def _highest_density_point(self, raw: np.ndarray, lat: np.ndarray) -> int:
        """Index of the F_T point with the highest NW self-density (deterministic)."""
        best_i, best_d = 0, -1.0
        for i in range(lat.shape[0]):
            d = self._density_latent(lat[i], lat)
            if d > best_d:
                best_d, best_i = d, i
        return best_i

    def _make_result(
        self,
        *,
        status: str,
        seed: int,
        params: dict,
        goal: GoalManifold,
        x0: np.ndarray,
        steps: List[dict],
        terminal: dict,
        adjusted_goal: Optional[GoalManifold] = None,
        binding_constraint: Optional[str] = None,
        closest_achievable: Optional[np.ndarray] = None,
    ) -> PlanResult:
        payload = json.dumps(
            {
                "input_hash": self.input_hash,
                "seed": seed,
                "params": params,
                "goal": goal.to_dict(),
                "actions": [s["action"] for s in steps],
                "status": status,
            },
            sort_keys=True,
        )
        plan_id = hashlib.sha256(payload.encode("utf-8")).hexdigest()
        return PlanResult(
            plan_id=plan_id,
            status=status,
            seed=int(seed),
            input_hash=self.input_hash,
            params=params,
            goal=goal.to_dict(),
            initial_state=np.asarray(x0, dtype=np.float64).tolist(),
            steps=steps,
            terminal=terminal,
            adjusted_goal=adjusted_goal.to_dict() if adjusted_goal is not None else None,
            binding_constraint=binding_constraint,
            closest_achievable=(
                np.asarray(closest_achievable, dtype=np.float64).tolist()
                if closest_achievable is not None
                else None
            ),
        )

    def synthesize_plan(
        self,
        x0: np.ndarray,
        goal: GoalManifold,
        forward_step_fn: Callable[[np.ndarray, np.ndarray], np.ndarray],
        candidate_actions_fn: Callable[[np.ndarray], List[np.ndarray]],
        *,
        start_time: str,
        step_duration_seconds: float,
        n_backward_paths: int = 512,
        beta: float = 1.5,
        beam_width: int = 16,
        seed: int = 42,
    ) -> PlanResult:
        """Synthesize the MAP action plan from x0 to the goal manifold.

        ALWAYS returns a :class:`PlanResult` (feasible / degraded /
        infeasible).  Never raises for infeasibility, never returns None.

        ``start_time`` is an ISO 8601 string supplied by the caller; step
        ``t`` is stamped ``start_time + t * step_duration_seconds`` by
        pure arithmetic — no clock is ever read.

        Infeasibility is checked two ways: the spec's test
        ``h_potential(x0, B_0) < 1e-4`` OR the goal's density against the
        forward terminal cloud ``F_T`` below ``1e-4`` (the reachability
        check the spec's own degradation paragraph implies — degradation
        is defined relative to ``F_T``).  Either trigger degrades toward
        the highest-density point of ``F_T``.
        """
        x0 = np.asarray(x0, dtype=np.float64)
        T = int(goal.horizon_steps)
        # Spec operating range is K = 8..32; the engine accepts 1..32 so
        # beam_width=1 gives the greedy-equivalence baseline used in tests.
        beam_width = int(min(max(beam_width, 1), 32))
        start_dt = _parse_iso(start_time)
        params = {
            "beta": float(beta),
            "beam_width": beam_width,
            "n_backward_paths": int(n_backward_paths),
            "seed": int(seed),
            "decay_lambda": self.decay_lambda,
            "bandwidth_x": self.h_x.tolist(),
            "bandwidth_mode": self.bandwidth_mode,
            "bandwidth_report": self.bandwidth_report,
            "kernel_mode": self.kernel_mode,
            "adaptive_k": self.adaptive_k,
            "start_time": start_time,
            "step_duration_seconds": float(step_duration_seconds),
        }

        clouds = self.build_backward_field(goal, n_paths=n_backward_paths, seed=seed)
        ess = list(self.last_field_ess_)

        # ---- reachability / infeasibility gate ----
        rng_ft = np.random.default_rng((int(seed) ^ 0xF7) % (2**32))
        ft_raw, ft_lat = self._forward_terminal_cloud(
            x0, goal, forward_step_fn, candidate_actions_fn, n_backward_paths, rng_ft
        )
        h_start = self.h_potential(x0, clouds[0])
        h_goal_vs_ft = self._density_latent(self._project(goal.target_mean), ft_lat)

        status = "feasible"
        eff_goal = goal
        binding: Optional[str] = None
        adjusted: Optional[GoalManifold] = None

        if h_start < INFEASIBILITY_H or h_goal_vs_ft < INFEASIBILITY_H:
            best_i = self._highest_density_point(ft_raw, ft_lat)
            ft_best = ft_raw[best_i]
            direction = ft_best - goal.target_mean
            chosen: Optional[GoalManifold] = None
            for s in np.linspace(0.0, 1.0, 21):
                mean_s = goal.target_mean + s * direction
                if self._density_latent(self._project(mean_s), ft_lat) >= INFEASIBILITY_H:
                    chosen = GoalManifold(
                        target_mean=mean_s,
                        target_min=goal.target_min + s * direction,
                        horizon_steps=T,
                        exceed_margin=goal.exceed_margin,
                    )
                    break
            # Exact binding constraint: worst normalized shortfall dimension.
            scale = np.std(self.X_raw, axis=0)
            scale = np.where(scale > 0, scale, 1.0)
            shortfall = np.maximum(0.0, goal.target_min - ft_best) / scale
            dim = int(np.argmax(shortfall))
            binding = (
                f"state dimension {dim}: target_min {goal.target_min[dim]:.6g} "
                f"exceeds best reachable terminal value {ft_best[dim]:.6g}"
            )
            if chosen is None:
                return self._make_result(
                    status="infeasible",
                    seed=seed,
                    params=params,
                    goal=goal,
                    x0=x0,
                    steps=[],
                    terminal={
                        "expected_terminal_state": None,
                        "target_mean": goal.target_mean.tolist(),
                        "target_min": goal.target_min.tolist(),
                        "goal_met": False,
                        "h_terminal": 0.0,
                    },
                    binding_constraint=binding,
                    closest_achievable=ft_best,
                )
            status = "degraded"
            adjusted = chosen
            eff_goal = chosen
            clouds = self.build_backward_field(eff_goal, n_paths=n_backward_paths, seed=seed)
            ess = list(self.last_field_ess_)

        # ---- beam search across F_t ∩ B_t with Doob h-tilting ----
        # Beam item: (cumulative score, state, [ActionStep], [per-step h])
        beams: List[Tuple[float, np.ndarray, List[ActionStep]]] = [(0.0, x0.copy(), [])]
        pruned_at: Optional[int] = None
        for t in range(T):
            expansions: List[Tuple[float, np.ndarray, List[ActionStep], bytes]] = []
            for score, state, steps in beams:
                cands = candidate_actions_fn(state)
                ordered = sorted(
                    (np.asarray(u, dtype=np.float64) for u in cands),
                    key=lambda u: u.tobytes(),
                )
                for u in ordered:
                    if self.constraint_fn is not None and not self.constraint_fn(state, u):
                        continue
                    nxt = np.asarray(forward_step_fn(state, u), dtype=np.float64)
                    h = self.h_potential(nxt, clouds[t + 1])
                    step = ActionStep(
                        step=t,
                        action=u.copy(),
                        expected_state=nxt.copy(),
                        goal_likelihood=h,
                    )
                    key = b"|".join(s.action.tobytes() for s in steps) + u.tobytes()
                    expansions.append(
                        (score + float(beta) * np.log(max(h, _EPS)), nxt, steps + [step], key)
                    )
            if not expansions:
                pruned_at = t
                break
            expansions.sort(key=lambda e: (-e[0], e[3]))
            beams = [(s, st, sp) for (s, st, sp, _k) in expansions[:beam_width]]

        if pruned_at is not None:
            best_state = max(beams, key=lambda b: self.h_potential(b[1], clouds[pruned_at]))[1]
            binding = (
                f"all candidate actions pruned by constraint_fn at step {pruned_at}"
                if self.constraint_fn is not None
                else f"no candidate actions available at step {pruned_at}"
            )
            return self._make_result(
                status="infeasible",
                seed=seed,
                params=params,
                goal=goal,
                x0=x0,
                steps=[],
                terminal={
                    "expected_terminal_state": None,
                    "target_mean": eff_goal.target_mean.tolist(),
                    "target_min": eff_goal.target_min.tolist(),
                    "goal_met": False,
                    "h_terminal": 0.0,
                },
                adjusted_goal=adjusted,
                binding_constraint=binding,
                closest_achievable=best_state,
            )

        _score, _final_state, best_steps = beams[0]
        step_records: List[dict] = []
        for st in best_steps:
            ts = _iso(start_dt + timedelta(seconds=float(step_duration_seconds) * st.step))
            conf = float(min(1.0, max(0.0, st.goal_likelihood * ess[st.step + 1])))
            step_records.append(
                {
                    "step": int(st.step),
                    "timestamp": ts,
                    "action": st.action.tolist(),
                    "expected_state": st.expected_state.tolist(),
                    "goal_likelihood": float(st.goal_likelihood),
                    "confidence": conf,
                    "binding_constraint": st.binding_constraint,
                }
            )
        terminal_state = best_steps[-1].expected_state if best_steps else x0
        h_terminal = self.h_potential(terminal_state, clouds[T])
        goal_met = bool(np.all(terminal_state >= eff_goal.target_min))
        terminal = {
            "expected_terminal_state": terminal_state.tolist(),
            "target_mean": eff_goal.target_mean.tolist(),
            "target_min": eff_goal.target_min.tolist(),
            "goal_met": goal_met,
            "h_terminal": float(h_terminal),
        }
        if status == "feasible" and not goal_met:
            # The bridge produced the best available trajectory but it does
            # not clear target_min: report honestly as degraded toward the
            # manifold edge rather than claiming a met goal.
            status = "degraded"
            if binding is None:
                scale = np.std(self.X_raw, axis=0)
                scale = np.where(scale > 0, scale, 1.0)
                shortfall = np.maximum(0.0, eff_goal.target_min - terminal_state) / scale
                dim = int(np.argmax(shortfall))
                binding = (
                    f"state dimension {dim}: best synthesized terminal value "
                    f"{terminal_state[dim]:.6g} below target_min "
                    f"{eff_goal.target_min[dim]:.6g}"
                )
        return self._make_result(
            status=status,
            seed=seed,
            params=params,
            goal=goal,
            x0=x0,
            steps=step_records,
            terminal=terminal,
            adjusted_goal=adjusted,
            binding_constraint=binding,
        )


# ---------------------------------------------------------------------------
# Plan verifier — how any auditor ensures step and timeline exactly
# ---------------------------------------------------------------------------


def verify_plan(
    plan: "PlanResult | dict",
    engine: RetroTOAEngine,
    forward_step_fn: Callable[[np.ndarray, np.ndarray], np.ndarray],
    *,
    h_tolerance: float = 1e-6,
    state_tolerance: float = 1e-9,
) -> dict:
    """Re-check a serialized plan step by step against the engine inputs.

    Checks per step: timestamp arithmetic (start + t * duration),
    constraint_fn satisfaction, expected_state == forward replay, and
    goal_likelihood h recomputed against a deterministically rebuilt
    backward field (same seed / n_paths) within ``h_tolerance``.
    Returns ``{"ok": bool, "steps": [{step, ok, checks}], "terminal_ok": bool}``.
    """
    d = plan.to_dict() if isinstance(plan, PlanResult) else dict(plan)
    params = d["params"]
    start_dt = _parse_iso(params["start_time"])
    duration = float(params["step_duration_seconds"])
    goal = GoalManifold.from_dict(d["goal"])
    eff_goal = GoalManifold.from_dict(d["adjusted_goal"]) if d.get("adjusted_goal") else goal

    if d["status"] == "infeasible":
        ok = len(d.get("steps", [])) == 0 and d.get("closest_achievable") is not None
        return {
            "ok": bool(ok),
            "steps": [],
            "terminal_ok": False,
            "note": "infeasibility verdict: no steps to verify; closest achievable point present"
            if ok
            else "infeasibility verdict malformed",
        }

    clouds = engine.build_backward_field(
        eff_goal,
        n_paths=int(params["n_backward_paths"]),
        seed=int(params["seed"]),
    )
    state = np.asarray(d["initial_state"], dtype=np.float64)
    step_results = []
    all_ok = True
    for rec in d["steps"]:
        t = int(rec["step"])
        checks: dict = {}
        expected_ts = _iso(start_dt + timedelta(seconds=duration * t))
        checks["timestamp_exact"] = rec["timestamp"] == expected_ts
        action = np.asarray(rec["action"], dtype=np.float64)
        if engine.constraint_fn is not None:
            checks["constraint_satisfied"] = bool(engine.constraint_fn(state, action))
        else:
            checks["constraint_satisfied"] = True
        replayed = np.asarray(forward_step_fn(state, action), dtype=np.float64)
        recorded = np.asarray(rec["expected_state"], dtype=np.float64)
        checks["state_replay_match"] = bool(
            np.allclose(replayed, recorded, atol=state_tolerance, rtol=0.0)
        )
        h = engine.h_potential(recorded, clouds[t + 1])
        checks["h_recompute_match"] = bool(abs(h - float(rec["goal_likelihood"])) <= h_tolerance)
        ok = all(checks.values())
        all_ok = all_ok and ok
        step_results.append({"step": t, "ok": ok, "checks": checks})
        state = replayed
    term = d["terminal"]
    terminal_ok = bool(
        term.get("expected_terminal_state") is not None
        and np.allclose(
            np.asarray(term["expected_terminal_state"], dtype=np.float64),
            state,
            atol=state_tolerance,
            rtol=0.0,
        )
        and bool(term.get("goal_met")) == bool(np.all(state >= eff_goal.target_min))
    )
    return {"ok": bool(all_ok and terminal_ok), "steps": step_results, "terminal_ok": terminal_ok}

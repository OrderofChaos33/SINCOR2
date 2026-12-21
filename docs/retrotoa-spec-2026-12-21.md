# RETROTOA — Backward Goal-Conditioned Action Synthesis

Spec: Court, Dec 21, 2026, 07:03 CST (main chat). This document is a faithful
reconstruction from the build brief issued the same morning; the verbatim
paste lives in the main chat transcript of Dec 21, 07:03 CST.

## Positioning

RETROTOA is a NEW, SEPARATE module alongside the existing forward TOA
(`src/sincor2/toa_decide.py`). The forward TOA is never modified, refactored,
or deprecated; both engines stay in service (Court, Dec 21, 07:04 CST).

Forward TOA samples trajectories forward from `x_0`, weights them with a
Nadaraya-Watson (NW) kernel, and collapses suboptimal paths. RETROTOA flips
the direction: anchor on a Target Goal Manifold

    G = { x_T : V(x_T) >= G* }

and solve for the Maximum A Posteriori (MAP) action sequence `u_{0:T-1}*`
bridging the actual current state `x_0` to `G`. The engine computes a
feasibility potential

    h_t(x_t) = P( x_T in G | x_t )

flowing backward from `T` to `0`, and uses `h_t` to warp the forward policy
into a goal-seeking trajectory (Doob's h-transform).

## Layer 1 — Inverse Nadaraya-Watson Transition Kernel

Store historical or simulated tuples `(x_i, u_i, x'_i, w_i)` where `x_i` is
state, `u_i` is action, `x'_i` is next state, and
`w_i = exp(-lambda * (t_now - t_i))` is a recency decay weight for
non-stationarity.

Instead of predicting `x'` given `(x, u)`, build a joint backward kernel
estimator answering: "Given that I need to land at target state `x_{t+1}`,
which prior states `x_t` and actions `u_t` most frequently produced it?"

- Anisotropic Gaussian kernel: scaled diagonal bandwidth matrix
  `H = diag(h_1, ..., h_d)` via Mahalanobis distance or Silverman's rule per
  state dimension, so large-scale variables (USD notional) don't drown out
  small-scale variables (slippage bps, volatility sigma).
- Hard constraint mask: before normalizing, zero out any sample `i` where
  `u_i` violates hard runtime invariants (e.g. `s_max`, POV cap, ADV limit,
  collateral bounds).

## Layer 2 — Backward Monte Carlo + Soft Value-to-Go (h-function)

Run `M` Monte Carlo walkers backward from `t = T` to `t = 0`:

- Seed the goal manifold (`t = T`): sample `M` terminal anchor states
  `x_T^(m) ~ p_G(x_T)` uniformly across the goal region (or biased slightly
  above `G*` via an exceed margin).
- Backward step (`t -> t-1`): for each walker at `x_{t+1}^(m)`, sample a
  predecessor pair `(x_t^(m), u_t^(m))` from the inverse NW kernel
  `p_hat(x_t, u_t | x_{t+1}^(m))`.
- Accumulate density into a reachability field: at each time slice `t`, a
  point cloud of backward-valid waypoints `B_t = {(x_t^(m), u_t^(m))}`.
- Likelihood score `h_t`: fit a lightweight NW kernel density estimator over
  `B_t`. For any candidate state `x`, `h_t(x)` answers: "How strongly does
  being at `x` at time `t` guarantee hitting the goal by `T`?"

## Layer 3 — Forward-Backward Bridge & Wave-Function Collapse

A backward-only plan can end at a state `x_0^req != x_0^actual`. The bridge
fixes this:

- Forward cone check: run a lightweight forward pass from the actual current
  state `x_0` for `T` steps (reusing the forward machinery), producing `F_t`.
- Doob h-transform tilting: at every forward step `t`, re-weight every
  candidate action `u_t` by multiplying its natural prior probability by the
  backward goal potential raised to `beta`:
  - `beta = 0`: standard unguided forward search.
  - `beta = 1`: exact Bayesian goal-conditioned trajectory.
  - `beta > 1`: aggressive greedy optimization toward the goal center.
- Collapse to the action plan: select the highest-joint-likelihood trajectory
  through the intersection `F_t ∩ B_t` using beam search (width K = 8–32).
  Output the deterministic sequence
  `[(t, u_t*, expected x_{t+1}*, confidence)]`.

## API skeleton (from the spec)

```python
@dataclass
class GoalManifold:
    target_mean: np.ndarray    # Desired terminal state x_T*
    target_min: np.ndarray     # Hard lower bounds to "meet or exceed"
    horizon_steps: int         # T
    exceed_margin: float = 0.05

@dataclass
class ActionStep:
    step: int
    action: np.ndarray             # u_t*
    expected_state: np.ndarray     # E[x_{t+1}]
    goal_likelihood: float         # h_{t+1}(x_{t+1}) in [0, 1]
    binding_constraint: Optional[str] = None

class RetroTOAEngine:
    def __init__(self, states, actions, next_states, timestamps,
                 bandwidth_x, decay_lambda=0.01, constraint_fn=None): ...
    def _inverse_nw_sample(self, x_next, rng): ...
    def build_backward_field(self, goal, n_paths=512, seed=42): ...
    def h_potential(self, x, cloud_t): ...
    def synthesize_plan(self, x0, goal, forward_step_fn,
                        candidate_actions_fn, n_backward_paths=512,
                        beta=1.5): ...
```

## Production hardening & edge cases (from the spec)

- Infeasible goal detection (graceful degradation): if
  `h_potential(x0, B_0) < 1e-4`, the goal lies outside the current reachable
  cone. Rather than hallucinating an impossible plan, automatically shrink
  `goal.target_min` along the vector from `goal.target_mean` toward the
  highest-density point in `F_T`, and return the Pareto-closest achievable
  goal alongside the exact binding constraint.
- Curse of dimensionality: NW kernels degrade rapidly above ~8–10 raw state
  dimensions. Project raw state vectors into a low-dimensional normalized
  latent space (e.g. 4–6 features) before computing distances.
- Adaptive bandwidth (k-NN scaling): in sparse regions fixed Gaussian
  bandwidths collapse weights to zero. Replace fixed `h_x` with the distance
  to the k-th nearest neighbor (e.g. `k = sqrt(N)`) so the inverse kernel
  stays smooth during regime shifts.

## Founder additions (Dec 21, 07:05 CST)

1. Add anything that improves ACCURACY.
2. GUARANTEED OUTPUT PLANS: the output must let the founder verify steps and
   times/timeline exactly. `synthesize_plan` always returns a typed
   `PlanResult` (feasible / degraded / explicit infeasibility verdict),
   serializable to JSON with exact arithmetic timestamps, plus a plan
   verifier that re-checks every step.
3. Hard gates: RETROTOA advises and synthesizes; it never authorizes. The
   decision-facing adapter mirrors `toa_decide`'s hard-gate refusals
   (treasury/funds, merges, deploys, legal, private keys, production).
   Gates live in the adapter only; the math engine stays pure.

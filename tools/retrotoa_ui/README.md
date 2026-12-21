# RETROTOA UI — internal, local, advisory only

A polished local web UI over the RETROTOA engine
(`src/sincor2/retro_toa.py`), running on the built-in demo dataset
(`src/sincor2/retro_toa_demo.py` — the synthetic fixture from the test
suite), so it produces a real plan the moment it opens.

INTERNAL ONLY (founder directive, 2026-12-21): RETROTOA is for Court's and
SINCOR's internal use. This UI is not a customer product, carries no
marketing surface, binds localhost only, and has NO execution capability
of any kind — the only operations are "synthesize a plan" and "verify a
plan". Plans are advisory; hard gates live in
`src/sincor2/retro_toa_adapter.py`.

## Launch

```bash
cd ~/workspace/sincor2-retrotoa-wt
PYTHONPATH=src:. ~/.venvs/sincor2/bin/python tools/retrotoa_ui/server.py
# -> http://127.0.0.1:8765/   (optional port: server.py 8770)
```

Stdlib only (`http.server`); no new dependencies.

## What it does

- Goal input: target state values, target minimums, horizon steps,
  exceed margin, start time, step duration, beta, beam width,
  backward-path count, seed.
- One-click run renders the plan as a timeline: every step with its exact
  arithmetic timestamp, action, expected state, goal likelihood `h`, and
  confidence bars, plus the terminal record (expected terminal state vs
  target, goal_met, h_terminal).
- Feasible / degraded / infeasible states render distinctly: degraded
  shows the adjusted goal and the named binding constraint; infeasible
  shows the closest achievable point.
- "Verify plan" runs `verify_plan` and shows the per-step pass/fail
  checklist (timestamp arithmetic, constraint satisfaction, forward
  replay, h recomputation).

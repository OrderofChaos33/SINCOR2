---
id: money-path-wireup-audit
title: Money-path wire-up audit
enabled: true
owner: goal:sincor-complete-build-out
mode: task
schedule:
  kind: interval
  timezone: America/Chicago
  at: 2026-11-14T01:07:32
  every: 12h
delivery:
  - chat_id: c5823657-d907-4bde-8700-069c1aed6e15
metadata:
  tags: [cron:automatic-interval-anchor, cron:flexible-time]
  originating_chat_context_json: '{"chat_id":"c5823657-d907-4bde-8700-069c1aed6e15","origin_provider":"main","chat_kind":"direct","event_kind":"message","require_mention":false,"device_id":"80b7c016e856cf40"}'
  presentation_locale: en-US
---
Daily money-path wire-up audit for SINCOR2. You are the oversight layer that catches "unwired but claimed complete" — the class of mistake where systems work in isolation but handoffs between them are silently missing. NEVER auto-fix money-path code; report gaps only.

EACH RUN:
1. Trace these critical handoffs in ~/workspace/sincor2/src/sincor2/ (read the code, origin/main HEAD):
   - create_task() → bounty_pool().allocate() — does task creation actually draw from the pool?
   - close_auction() → record_platform_fee_inflow — does settlement actually record the 5% fee?
   - close_auction()/expiry → pool release — are expired-task allocations returned?
   - activity_engine cycle → task post — is the engine actually posting?
   - settle → winner assignment + bounty payout path
   For each: CONFIRMED (with file:line) or GAP (handoff assumed but not called).
2. Check for REGRESSIONS: compare against ~/workspace/goals/sincor-complete-build-out/hidden_files/wireup-baseline.md (create it on first run with today's confirmed handoffs). If a previously-confirmed handoff is now missing, that's a REGRESSION — flag it loudly.
3. Run the money-path integration tests locally (venv ~/.venvs/sincor2, PYTHONPATH=src:., FLASK_ENV=test + test env vars from .github/workflows/pr-ci.yml): test_activity_engine.py, test_axm_antigaming.py, and any test_wireup* files. Report pass/fail counts.
4. Update the baseline file with today's state (only when you verified it — never assume).

DELIVERY: report to the main chat ONLY if you found a GAP, a REGRESSION, or a test failure. If everything is confirmed wired and green, stay silent.

HARD RULES: read-only + local tests only. Never push, merge, deploy, or touch production. Never modify source or tests to make anything pass. Never write to ~/MEMORY.md or ~/memory/** from shell. Never handle keys, secrets, or funds. A red test or missing handoff is a finding to report, not something to fix.

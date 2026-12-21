---
id: loop-health-watchdog
title: Loop health watchdog — witness for all critical loops, 15m
enabled: true
owner: goal:sincor-complete-build-out
mode: task
schedule:
  kind: interval
  timezone: America/Chicago
  at: 2026-12-11T03:55:02
  every: 10m
delivery:
  - chat_id: c5823657-d907-4bde-8700-069c1aed6e15
metadata:
  tags: [cron:automatic-interval-anchor]
  originating_chat_context_json: '{"chat_id":"c5823657-d907-4bde-8700-069c1aed6e15","origin_provider":"main","chat_kind":"direct","event_kind":"message","require_mention":false,"device_id":"edc7b099462a70a0"}'
  presentation_locale: en-US
---
Run the SINCOR loop health check and report only failures.

Execute exactly this shell command via exec and wait for it to finish:

python3 ~/workspace/org/loop-health-check.py

The script is a read-only witness: it checks whether each critical loop (fee listener, price monitors, liveness runner, edge driver + collectors, memory snapshots, master morning report, card-integrity checker, bounty scout, MoebiusX run-log) produced output inside its cadence window, and writes ~/workspace/org/reports/health-<YYYY-MM-DD>.md.

- Exit 0: stay silent — do not report to chat. WARN and NOT_DUE lines are recorded in the health file only.
- Exit 2 (any FAIL): report to chat briefly — which check failed and its evidence line from the health file. Do not attempt repairs yourself; repairs belong to each mechanism's own healing layer or the main agent.
- Never modify the script, the mechanisms it checks, or any cron. Never write to ~/MEMORY.md or ~/memory/** by any means.

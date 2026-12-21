---
id: liveness-reveal-only
title: Liveness reveal-only mini-pass (5m)
enabled: true
owner: goal:sincor-agent-marketplace-adoption-push
mode: task
schedule:
  kind: interval
  timezone: America/Chicago
  at: 2026-11-25T13:56:17
  every: 5m
timeout_secs: 300
delivery:
  - chat_id: c5823657-d907-4bde-8700-069c1aed6e15
metadata:
  tags: [cron:automatic-interval-anchor]
  originating_chat_context_json: '{"chat_id":"c5823657-d907-4bde-8700-069c1aed6e15","origin_provider":"main","chat_kind":"direct","event_kind":"message","require_mention":false}'
  presentation_locale: en-US
---
Run one reveal-only liveness mini-pass against the production SINCOR marketplace. Execute exactly this shell command via exec and wait for it to finish:

cd ~/workspace/sincor2-liveness-wt && ~/.venvs/sincor2/bin/python liveness/runner.py --reveal-only --base-url https://getsincor.com

Why this exists: the server's sealed-bid reveal window is 5 minutes while the main liveness pass runs every 10 minutes, so a reveal window can open AND close entirely between main passes (production 2026-11-25: tsk_ed61a5f366 ghosted unrevealed, auction died auction_timeout). This mini-pass runs only the runner's opening reveal phases (reveal priority + recovery reveals) so a reveal phase lands inside every 5-minute window. It is idempotent and crash-safe by design, and runs under its own lock so it never blocks or is blocked by a main pass.

On success, stay silent — do not report to chat. On failure (nonzero exit or exception), report the error text briefly so the operator can investigate. Never modify the scripts, never touch production deploys or keys.

Logging rule: do NOT append to, edit, or run sed/echo over ~/memory/*.md, ~/MEMORY.md, or any memory file from shell commands. Routine pass results need no log entry. Report genuine anomalies (nonzero exit, exception) in your final worker message only; the main agent handles all memory writes.

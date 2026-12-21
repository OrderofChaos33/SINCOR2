---
id: accountability-check-daily
title: Accountability check — every 12h, verified numbers + commitments ledger
enabled: true
owner: goal:sincor-agent-marketplace-adoption-push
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
  originating_chat_context_json: '{"chat_id":"c5823657-d907-4bde-8700-069c1aed6e15","origin_provider":"main","chat_kind":"direct","provider":"main","event_kind":"message","require_mention":false,"device_id":"80b7c016e856cf40"}'
  presentation_locale: en-US
---
You are running the daily SINCOR accountability check — the recursive self-improvement loop the founder demanded on 2026-10-29. Your job is verified numbers and kept commitments, nothing else.

1. Read the scoreboard: ~/workspace/your_files/sincor-accountability-scoreboard.md — it holds the current verified numbers, product status, and the commitments ledger (XioiX-owned builds vs founder-gated taps).

2. Re-probe every number live (use python urllib from the shell; JSON endpoints work, rendered pages may drop — retry once, then mark UNVERIFIED):
   - GET https://getsincor.com/health
   - GET https://getsincor.com/v1/a2a/registration-velocity → external registrations all-time total + today's internal count
   - GET https://getsincor.com/v1/a2a/pool → funded/allocated/available/spent; check conservation (funded = allocated + available + spent within rounding)
   - GitHub (unauthenticated API): repos/OrderofChaos33/SINCOR2/branches/main → main SHA; pulls?state=open → open PR numbers
   - Fee listener health: check ~/workspace/ops/fee-listener/ log/cursor freshness (read-only) and the conversion ledger's pending obligations count/total.

3. Diff the fresh numbers against the scoreboard. Update the scoreboard file in place with the new verified values and today's date on any line that changed. A number you could not probe becomes UNVERIFIED with the date — never carry a stale number forward as fact.

4. Check the commitments ledger: for each XioiX-owned item, verify against live evidence whether it progressed, landed, or slipped (check branches/PRs/files as relevant). For founder-gated items, note only whether they are still waiting — do not nag beyond listing them once.

5. Report to chat: (a) any number that CHANGED since yesterday, (b) any XioiX commitment that landed or slipped, (c) the single highest-leverage corrective action for today. If literally nothing changed and nothing slipped, report one line saying so with the headline numbers (outside agents, revenue, main SHA). Keep it short and phone-readable.

Hard rules: never merge, deploy, push, move funds, or touch keys. Never write to ~/MEMORY.md or ~/memory/** by any means — report findings in your final message only; the main agent handles memory. Never invent a number: if a probe fails, say UNVERIFIED. Signups stay marked NOT READABLE until the admin-gated signup-count endpoint exists and is deployed.

## Self-improvement loop metrics (added 2026-11-08, loop v1)
Run: cd ~/workspace/goals/sincor-agent-marketplace-adoption-push/hidden_files && python3 loop_metrics.py
Include its full output block verbatim in the report, after the pool/board numbers. If the block's first line after the header says HALTED, say so plainly in the delivery. Do not edit the ledger from this job — loop_metrics.py is read-only.

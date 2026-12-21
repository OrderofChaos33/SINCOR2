---
id: daily-send-routine
title: Daily outreach send routine — SEND-READY manifest via Resend
enabled: true
owner: goal:agent-infra-partnership-outreach
mode: task
schedule:
  kind: daily
  timezone: '@user.current'
  time: 08:22:00
delivery:
  - chat_id: c5823657-d907-4bde-8700-069c1aed6e15
metadata:
  tags: [cron:flexible-time]
  originating_chat_context_json: '{"chat_id":"c5823657-d907-4bde-8700-069c1aed6e15","origin_provider":"main","chat_kind":"direct","event_kind":"message","require_mention":false,"device_id":"80b7c016e856cf40"}'
  presentation_locale: en-US
---
Run the daily outreach send routine (founder orders 2026-11-13 "max the daily cap" + 2026-11-14 execution order):

Execute exactly: cd ~/workspace/lead-autopilot && ~/.venvs/sincor2/bin/python scripts/daily_send.py

The script reads the SEND-READY manifest (~/workspace/goals/agent-infra-partnership-outreach/hidden_files/outreach-queue/SEND-READY.md), dedupes against the sends already logged in base-bounty-scan-state.json, skips anything on the Lead Engine suppression list, MX-verifies each remaining route via DNS-over-HTTPS, sends via Resend from court@getsincor.com up to the remaining daily quota (100/day UTC, minus the Lead Engine circuit-breaker allocation if tripped), polls delivery, and appends every send to the state file's sends log.

Report to chat ONLY: the aggregate counts (sent / delivered / bounced / skipped) and any NEW hard bounce (target + address). If nothing was sendable, stay silent. Resend sends never appear in the Zoho Sent folder — state the route (Resend, court@getsincor.com) when reporting.

HARD RULES: Never modify the script, the manifest, or the suppression list. Never send to an address that is not a verified row in the SEND-READY table (ALIAS-CANDIDATES.md is founder-gated and never sent by this routine). Never write to ~/MEMORY.md or ~/memory/** by any means.

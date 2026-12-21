---
id: crm-sync-30m
title: CRM sync — every 30m, lead bank → CRM with seat assignment
enabled: true
owner: goal:make-money
mode: task
schedule:
  kind: interval
  timezone: America/Chicago
  at: 2026-12-11T03:57:51
  every: 15m
delivery:
  - chat_id: c5823657-d907-4bde-8700-069c1aed6e15
metadata:
  tags: [cron:automatic-interval-anchor]
  originating_chat_context_json: '{"chat_id":"c5823657-d907-4bde-8700-069c1aed6e15","origin_provider":"main","chat_kind":"direct","event_kind":"message","require_mention":false,"device_id":"edc7b099462a70a0"}'
  presentation_locale: en-US
---
Keep the lead → CRM pipeline continuous so it is the biggest engine: every 30 minutes run `python3 ~/workspace/crm/crm_sync.py`, which folds new lead-bank captures and new sent-log events into ~/workspace/crm/crm.json and runs the seat assignment (crm_assign) on every sync. Idempotent; it never sends email and never changes send cadence or caps.

After each run, check the counts: lead-bank.json entries vs crm.json record_count. If they diverge by more than the captures in flight, or the sync errors, report the breakage once (counts, error, last synced_at). If the sync is clean, stay silent — no routine report.

Never write to ~/MEMORY.md or ~/memory/**. Never send email. Never modify the lead bank's contents (read-only).

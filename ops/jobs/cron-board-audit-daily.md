---
id: cron-board-audit-daily
title: Cron board audit — daily job/run counts from scheduler records
enabled: true
owner: goal:make-money
mode: task
schedule:
  kind: daily
  timezone: America/Chicago
  time: 07:50:00
delivery:
  - chat_id: c5823657-d907-4bde-8700-069c1aed6e15
metadata:
  tags: [cron:exact-time]
  originating_chat_context_json: '{"chat_id":"c5823657-d907-4bde-8700-069c1aed6e15","origin_provider":"main","chat_kind":"direct","event_kind":"message","require_mention":false,"device_id":"edc7b099462a70a0"}'
  presentation_locale: en-US
---
Daily cron board audit. Produce ONE compact verified block for the main chat, from scheduler records only, never from memory:

1. Current board: total schedules, enabled count, disabled count (use cron.status and cron.list with include_disabled=true). Split out platform system jobs (feed-pulse-*, profile-image) from SINCOR's own jobs so both numbers are plain.
2. Yesterday vs the day before (America/Chicago days), from scheduler.job_runs records: total runs and distinct jobs that ran, each day. Use muse.db against scheduler.job_runs (scheduled_for_utc is epoch seconds; Chicago day boundaries are 06:00 UTC).
3. Mutations in the last 24h from scheduler.cron_mutations: every add, update, remove, enable, disable, with job_id. If a remove or disable happened, name it and say so plainly at the top.
4. Flag any enabled job with no run in the last 36 hours (excluding weekly/monthly jobs whose schedule explains the gap).
5. Deliver the block to the main chat in this shape, nothing else:
   "Cron board: N schedules, N enabled (N ours, N system). Runs yesterday X across N jobs vs Y across N jobs the day before. Changes 24h: ... Stalled: ..."
If everything is normal and counts rose or held, still deliver the block — this report exists so the numbers are never in dispute.

Hard rules: never write to ~/MEMORY.md or ~/memory/**. Never add, remove, enable, or disable any job from this audit — report only.

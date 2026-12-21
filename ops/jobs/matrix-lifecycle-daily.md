---
id: matrix-lifecycle-daily
title: Matrix lifecycle — re-engagement bursts, cold storage, decline purge — daily 07:45
enabled: true
owner: goal:make-money
mode: task
schedule:
  kind: daily
  timezone: America/Chicago
  time: 07:45:00
timeout_secs: 3600
delivery:
  - chat_id: c5823657-d907-4bde-8700-069c1aed6e15
metadata:
  tags: [cron:exact-time]
  originating_chat_context_json: '{"chat_id":"c5823657-d907-4bde-8700-069c1aed6e15","origin_provider":"main","chat_kind":"direct","event_kind":"message","require_mention":false,"device_id":"edc7b099462a70a0"}'
  presentation_locale: en-US
---
Run the daily Matrix lifecycle pass. Governing document: ~/workspace/org/MATRIX-RULES.md — read it first, every run; it wins over anything in this body. CRM schema reference: ~/workspace/crm/SCHEMA.md. This job NEVER sends email; it only moves records between lifecycle states in ~/workspace/crm/crm.json (write back atomically — temp file, then replace — preserving every field you do not own). Send/reply evidence: ~/workspace/crm/reply-outcomes.jsonl and ~/workspace/goals/make-money/hidden_files/sent-log.jsonl.

TRANSITIONS (rules §2):
1. RE-ENGAGEMENT ENTRY: a record whose Touch 7 (breakup) was sent 90 or more days ago with no reply since enters the 3-touch re-engagement burst: set its lifecycle state to re-engagement, next_touch_number = burst Touch 1, next_touch_date = Touch 7 send date + 90 days, next_touch_lane = warm. (Burst spacing is Day 0/2/5 with a new angle; the scoring and runner passes advance a burst once entered — your job is the entry transition and the exits below.)
2. COLD STORAGE: a record whose re-engagement burst completed (3 burst touches sent) with no reply moves to cold storage: terminal state "cold storage", next_touch_number / next_touch_date / next_touch_lane cleared. Cold storage is a state, not a deletion — the record is retained in crm.json.
3. DECLINE / OPT-OUT PURGE: any record with a decline or opt-out in the reply logs is terminal: set its terminal state (declined / opted out), clear its next_touch_* fields, and remove it from every queue (scoring queue, send queues, burst queue) — declines and opt-outs never recycle (§2 rule 4) — while the record itself is retained in crm.json.

REPORT: one short summary — records entered into re-engagement (count), records moved to cold storage (count), declines/opt-outs purged from queues (count). Name any record whose correct state you could not determine from the logs instead of guessing it.

HARD RULES: never write to ~/MEMORY.md or ~/memory/** by any means. Never send email. Never delete a CRM record.

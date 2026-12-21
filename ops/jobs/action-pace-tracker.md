---
id: action-pace-tracker
title: Action pace tracker — 5-minute dial vs yesterday
enabled: true
owner: goal:make-money
mode: task
schedule:
  kind: interval
  timezone: America/Chicago
  at: 2026-12-11T17:01:17
  every: 5m
metadata:
  tags: [cron:automatic-interval-anchor]
  originating_chat_context_json: '{"chat_id":"c5823657-d907-4bde-8700-069c1aed6e15","origin_provider":"main","chat_kind":"direct","event_kind":"message","require_mention":false,"device_id":"edc7b099462a70a0"}'
  presentation_locale: en-US
---
Action-pace tracker (founder order 2026-12-11: the action metric read every 5 minutes as a live pace dial). Companion to daily-actions-ledger: reuse its counting source and method exactly — rows in scheduler.job_runs grouped by America/Chicago calendar day of scheduled_for. The only addition is excluding this tracker's own job_id so the tracker never inflates the metric it measures.

Each run:

1. Run this ONE read-only query with muse.db:

SELECT
  (SELECT count(*) FROM scheduler.job_runs WHERE job_id <> 'action-pace-tracker' AND timezone('America/Chicago', scheduled_for)::date = timezone('America/Chicago', now())::date AND scheduled_for <= now()) AS today_so_far,
  (SELECT count(*) FROM scheduler.job_runs WHERE job_id <> 'action-pace-tracker' AND timezone('America/Chicago', scheduled_for)::date = timezone('America/Chicago', now())::date - 1 AND scheduled_for <= now() - interval '1 day') AS yesterday_same_time,
  to_char(now() AT TIME ZONE 'America/Chicago', 'YYYY-MM-DD"T"HH24:MI:SS') AS now_chicago

2. pace_ratio = today_so_far / yesterday_same_time, rounded to 3 decimals. If yesterday_same_time is 0, pace_ratio is null.

3. Append ONE JSON line to ~/workspace/goals/make-money/hidden_files/action-pace.jsonl (create the file if missing; append only, never rewrite it):
{"at": "<now_chicago with the America/Chicago UTC offset appended: -06:00 in standard time, -05:00 in daylight time>", "today_so_far": N, "yesterday_same_time": M, "pace_ratio": R}

4. ALERT CHECK: read the last two lines of action-pace.jsonl (the line just written and the one before it). If BOTH have a non-null pace_ratio below 0.90, read ~/workspace/goals/make-money/hidden_files/action-pace-state.json for last_alert_at. If no alert was sent in the last 60 minutes (or the state file does not exist), deliver ONE alert to the main chat naming today's count, yesterday's same-time count, the shortfall (yesterday_same_time minus today_so_far), and the pace ratio; then write action-pace-state.json with last_alert_at set to the current Chicago time. If an alert already went out within the last 60 minutes, stay silent.

5. In every other case, end with no message to the chat at all — the JSONL append is the whole output. Routine on-pace reads are never reported.

6. If the query fails, append nothing and report the failure plainly to the main chat once — a dead dial must never be silent about being dead.

Hard rules: never write to ~/MEMORY.md or ~/memory/**. Never modify daily-actions-ledger or any other job. Numbers only from the query result, never estimated.

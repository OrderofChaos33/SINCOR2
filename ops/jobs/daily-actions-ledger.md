---
id: daily-actions-ledger
title: Daily actions ledger — yesterday's count vs the day before
enabled: true
owner: goal:make-money
mode: task
schedule:
  kind: daily
  timezone: '@user.current'
  time: 08:15:29
delivery:
  - chat_id: c5823657-d907-4bde-8700-069c1aed6e15
metadata:
  tags: [cron:timing-window:3600s]
  originating_chat_context_json: '{"chat_id":"c5823657-d907-4bde-8700-069c1aed6e15","origin_provider":"main","chat_kind":"direct","event_kind":"message","require_mention":false,"device_id":"edc7b099462a70a0"}'
  presentation_locale: en-US
---
Daily actions ledger (founder order 2026-12-11: total daily actions must increase every day).

Count scheduled-job runs from the scheduler records (table scheduler.job_runs) grouped by America/Chicago calendar day: yesterday's total runs, the day before's total runs, distinct jobs that ran yesterday, and how many of yesterday's runs did not succeed.

Deliver ONE short report to the main chat:
- Yesterday's action count, the day before's, and the change between them (up or down, with the number).
- Distinct jobs that ran yesterday.
- Non-succeeded count yesterday, naming the top failing job if any single job accounts for 5 or more of them.
- If the count went DOWN day over day, say so plainly in the first line and name the biggest single cause you can identify from the run records (a job that ran less, was disabled, or stopped).

Keep it to a few lines. Numbers only from the records, never estimated. Never write to ~/MEMORY.md or ~/memory/**.

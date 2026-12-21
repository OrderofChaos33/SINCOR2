---
id: reply-sla-audit-daily
title: Reply SLA audit — independent daily count of replies and breaches
enabled: true
owner: goal:sincor-agent-marketplace-adoption-push
mode: task
schedule:
  kind: daily
  timezone: America/Chicago
  time: 07:05:00
delivery:
  - chat_id: c5823657-d907-4bde-8700-069c1aed6e15
metadata:
  tags: [cron:exact-time]
  originating_chat_context_json: '{"chat_id":"c5823657-d907-4bde-8700-069c1aed6e15","origin_provider":"main","chat_kind":"direct","event_kind":"message","require_mention":false,"device":"app-audio","device_id":"edc7b099462a70a0","voice_call_id":"423B289E-A341-48A3-BC57-6308B818B9D0"}'
  presentation_locale: en-US
---
Reply SLA audit (founder order 2026-12-18: overlapping accountability, a second pair of eyes under a different goal than the enforcer).

Read, for the previous calendar day (America/Chicago):
- ~/workspace/goals/make-money/hidden_files/reply-sla-breaches.jsonl (the enforcer's append-only breach log)
- ~/workspace/crm/reply-outcomes.jsonl (sent replies)
- ~/workspace/goals/make-money/hidden_files/outreach-50/sent-log.jsonl
- Open threads in ~/memory/people/*.md

Report to the main chat in one short message, numbers only from those files:
1. Replies sent yesterday (count from the logs).
2. SLA breaches yesterday (count and each prospect by name, with age and what finally happened).
3. Anything still owed right now (a prospect waiting on a reply, docs, a spec, or a link), named, with how long it has been waiting.
If all three are clean, say so in one line. Never write to ~/MEMORY.md or ~/memory/** by any means. Never send email. This job only reads and reports; the enforcer acts.

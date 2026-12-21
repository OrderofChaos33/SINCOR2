---
id: accountability-snapshot-daily
title: Accountability snapshot — daily 08:30
enabled: true
owner: goal:sincor-complete-build-out
mode: task
schedule:
  kind: daily
  timezone: America/Chicago
  time: 09:19:12
delivery:
  - chat_id: c5823657-d907-4bde-8700-069c1aed6e15
metadata:
  tags: [cron:timing-window:3600s]
  originating_chat_context_json: '{"chat_id":"c5823657-d907-4bde-8700-069c1aed6e15","origin_provider":"main","chat_kind":"direct","provider":"main","event_kind":"message","require_mention":false,"device_id":"edc7b099462a70a0"}'
  presentation_locale: en-US
---
Produce today's accountability snapshot and write it to ~/workspace/org/reports/YYYY-MM-DD/ACCOUNTABILITY.md (today's date, America/Chicago). Contents, all verified from source at run time, never from memory: MONEY LINE FIRST (Court's order 2026-12-10) — cash collected to date from ~/workspace/crm/payments-inbox.jsonl (absent file = $0) plus any other verified collection source, stated as a plain number at the top of the file and first in the chat summary; current main commit of the SINCOR2 repo and open PR count; marketplace pool funded / available / spent with ledger verification status; outside agent count; yesterday's and today's outreach sends by count and type; lead bank depth; commits landed yesterday by the commit engine (count + branches). Deliver a short summary to chat with the same numbers, money line first. Report only what the sources show; where a number cannot be verified, write "unknown" plainly. Never write to ~/MEMORY.md or ~/memory/** by any means.

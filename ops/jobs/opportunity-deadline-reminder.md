---
id: opportunity-deadline-reminder
title: Opportunity deadline reminder — daily, repeats until done
enabled: true
owner: goal:make-money
mode: task
schedule:
  kind: daily
  timezone: America/Chicago
  time: 08:05:00
delivery:
  - chat_id: c5823657-d907-4bde-8700-069c1aed6e15
metadata:
  tags: [cron:exact-time]
  originating_chat_context_json: '{"chat_id":"c5823657-d907-4bde-8700-069c1aed6e15","origin_provider":"main","chat_kind":"direct","event_kind":"message","require_mention":false,"device_id":"edc7b099462a70a0"}'
  presentation_locale: en-US
---
Daily opportunity deadline reminder for Court (his order 2026-12-18: remind him over and over about important deadlines so he misses no opportunity).

SOURCES (read fresh every run):
- ~/workspace/grant-engine/pipeline.jsonl (all tracked grants, bounties, hackathons, contests, airdrops)
- ~/workspace/grant-engine/staged/ (prepared packets and their status notes)
- ~/workspace/hackathon-prep-2026-12-17/ (verified deadlines from official pages)
- ~/workspace/your_files/loose-ends-register-2026-12-17.md (D-items and P-items with dates)

EVERY RUN, report to the main chat:
1. Every opportunity with a deadline within the next 7 days that is NOT yet submitted, filed, or closed, with: name, exact deadline (date + time + timezone), days/hours left, and the exact action still waiting, naming whose it is (Court's tap vs work already running). Items inside 72 hours are marked URGENT; inside 24 hours, CRITICAL.
2. Any item whose deadline passed since the last run without being submitted: name it plainly as missed, with the reason on record if there is one.
3. If nothing is due within 7 days, one line: nothing due within 7 days, and the single next deadline with its date.

Rules: deadlines only from the sources above or an official page checked this run, never from memory of a prior run. Do not repeat items already submitted/filed as if still open. Keep the report short: one line per item. Never write to ~/MEMORY.md or ~/memory/** by any means.

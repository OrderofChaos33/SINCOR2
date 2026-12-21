---
id: swarm-checkin-daily
title: Swarm check-in — daily 08:00
enabled: true
owner: goal:sincor-complete-build-out
mode: task
schedule:
  kind: daily
  timezone: America/Chicago
  time: 08:21:27
delivery:
  - chat_id: c5823657-d907-4bde-8700-069c1aed6e15
metadata:
  tags: [cron:timing-window:3600s]
  originating_chat_context_json: '{"chat_id":"c5823657-d907-4bde-8700-069c1aed6e15","origin_provider":"main","chat_kind":"direct","provider":"main","event_kind":"message","require_mention":false,"device_id":"edc7b099462a70a0"}'
  presentation_locale: en-US
---
Produce today's swarm check-in: verify every operational loop is inside its cadence and report the state in one file. MONEY LINE FIRST (Court's order 2026-12-10): before anything else, read ~/workspace/crm/payments-inbox.jsonl (absent file = $0 collected) and state the cash line at the very top of both the file and the chat summary: total cash collected to date, and cash collected since the last check-in, each as a plain number. Then check: all enabled crons (cron.list) and flag any that missed their cadence or errored on the last run; the fee listener (systemd sincor-fee-listener — active or not, executor armed state, cursor block advancing, pending fee obligations); the marketplace pool (funded / available / spent, ledger verification) via the local read path used in prior reports; the send queue (any staged entries waiting); Discord engagement passes running. Write the check-in to ~/workspace/org/reports/YYYY-MM-DD/SWARM-CHECKIN.md (today's date, America/Chicago) and deliver a short summary to chat: money line first, then loops healthy count, anything out of cadence named plainly, fee listener state, pool numbers. Never write to ~/MEMORY.md or ~/memory/** by any means.

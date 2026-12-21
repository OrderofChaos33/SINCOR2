---
id: daily-value-tally
title: Daily value tally — 2020 baseline, running total
enabled: true
owner: goal:make-money
mode: task
schedule:
  kind: daily
  timezone: '@user.current'
  time: 21:55:19
delivery:
  - chat_id: c5823657-d907-4bde-8700-069c1aed6e15
metadata:
  tags: [cron:timing-window:3600s]
  originating_chat_context_json: '{"chat_id":"c5823657-d907-4bde-8700-069c1aed6e15","origin_provider":"main","chat_kind":"direct","event_kind":"message","require_mention":false,"device":"app-audio","device_id":"edc7b099462a70a0","voice_call_id":"7499C821-A421-445E-A20A-87D99E33A68E"}'
  presentation_locale: en-US
---
Daily value tally (standing order from Court, Dec 5, 2026: keep tabs on value creation forever, added to what was previously established, as a baseline estimate on 2020 human rates).

Ledger: ~/workspace/org/value-ledger.md. Rate card (fixed unless Court changes it): senior software/security engineer $150/hr; compliance/legal consultant $200/hr; DevOps/infrastructure $125/hr; technical writer/copywriter $75/hr. Every hour is an estimate of human time for equivalent work, no AI.

Each run (evening):
1. Read the ledger and today's dated log at ~/memory/YYYY-MM-DD.md (today's date in America/Chicago). Also check the day's deliverables the log cites (PR numbers, test counts, files) — only completed, VERIFIED work counts. In-flight work, promises, background loops that only maintain state, and anything the log marks unfinished do not count.
2. If today's section is already in the ledger, do nothing further and end silently. If the day has no completed, verified work, end silently — never manufacture a report.
3. Otherwise append today's dated section to the ledger: itemized lines with hours, rate, and value, the day total, and update the Running total line (baseline $650,000 through Dec 4, 2026 + every dated day). Use file tools with exact edits; write the new section and the updated total in one pass so the file never shows a stale total.
4. Value created is cost avoided, NOT money earned. Never count cash, revenue, or payments in this ledger. Outside revenue is $0 until a payment lands; if a payment lands, it is reported separately in the money-path record, not here.
5. After updating the ledger, report to the main chat in one short message: today's total, the running total, and the two or three biggest lines. Plain numbers only, no filler.
6. Never write to ~/MEMORY.md or ~/memory/** by any means. The ledger and the dated log are the only files this job touches, and it never edits dated logs — it only reads them.

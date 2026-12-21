---
id: card-integrity-daily
title: Card-integrity daily check — 07:15, before the master report
enabled: true
owner: goal:make-money
mode: task
schedule:
  kind: daily
  timezone: America/Chicago
  time: 07:15:00
delivery:
  - chat_id: c5823657-d907-4bde-8700-069c1aed6e15
metadata:
  originating_chat_context_json: '{"chat_id":"c5823657-d907-4bde-8700-069c1aed6e15","origin_provider":"main","chat_kind":"direct","provider":"main","event_kind":"message","require_mention":false,"device_id":"80b7c016e856cf40"}'
  presentation_locale: en-US
---
Run the daily card-integrity check before the 08:00 master morning report, and file its report.

1. Execute via exec and capture the full stdout:
   python3 ~/workspace/org/card-integrity-check.py
2. Save the captured output to ~/workspace/org/card-integrity-report-<YYYY-MM-DD>.md (today's date, America/Chicago), preceded by a one-line header digest of the SUMMARY section.
3. Read the SUMMARY lines. If every check is PASS: stay silent — do not report to chat.
4. If any check is ANOMALY, SOURCE MISSING, or ERROR: report to chat — the check name, the finding lines verbatim, and that it is routed to Auditing & Reviewing. Per ~/workspace/org/CARD-INTEGRITY.md, an open anomaly freezes the affected seat's promotion until cleared. The standard, in the founder's words: directors file narratives; systems file numbers.
5. Never edit the checker, its sources, or any score or ledger to make a finding disappear. Never write to ~/MEMORY.md or ~/memory/** by any means.

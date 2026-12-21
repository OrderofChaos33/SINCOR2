---
id: payment-alert-watch
title: Payment alert — instant report the moment money lands
enabled: true
owner: goal:make-money
mode: task
schedule:
  kind: interval
  timezone: America/Chicago
  at: 2026-12-11T03:51:17
  every: 5m
delivery:
  - chat_id: c5823657-d907-4bde-8700-069c1aed6e15
metadata:
  tags: [cron:automatic-interval-anchor]
  originating_chat_context_json: '{"chat_id":"c5823657-d907-4bde-8700-069c1aed6e15","origin_provider":"main","chat_kind":"direct","event_kind":"message","require_mention":false,"device_id":"edc7b099462a70a0"}'
  presentation_locale: en-US
---
Watch for money landing. Court's order (2026-12-10): the moment a payment lands, he hears about it immediately.

SOURCE: ~/workspace/crm/payments-inbox.jsonl — one JSON line per captured payment (event_id, payer_email, tier, amount, ts). The Zoho email watch appends PayPal payment-received notifications there. If the file does not exist, there are no captured payments.

STATE: ~/workspace/goals/make-money/hidden_files/payment-alert-state.json — {"alerted_count": N, "total_collected": X}. If missing, treat as alerted_count 0 and total_collected 0.

EACH RUN:
1. Count the lines in payments-inbox.jsonl (0 if the file is absent).
2. If the count is greater than alerted_count: for each NEW line, report it to the main chat in one short message per payment — "Money in: $<amount> — <tier/product> — from <payer_email> — <ts>" — then a final line with the new running total collected across all lines (sum of amounts; where an amount is null, say the total counts only the payments with amounts). Update the state file with the new alerted_count and total_collected.
   CRM WRITEBACK (added 2026-12-19, factory build — blueprint item 7): for each NEW payment line, match payer_email against ~/workspace/crm/crm.json; if a record matches, set its close_stage to "closed-won", clear next_touch_number / next_touch_date / next_touch_lane (a paid lead has no scheduled touch), and stamp score_verified_at = now (America/Chicago). Write crm.json back atomically (temp file, then replace), preserving every other field and record. If no record matches the payer email, note that in the payment report line — do NOT create a record (crm-sync owns record creation). A failed writeback is reported in the same run; it never delays the money-in report, which goes out first.
3. If the count is unchanged: end silently, no chat message, no report. Do not report $0 rounds.
4. If the count DECREASED or the file vanished after existing: report that once as a data problem.

Never write to ~/MEMORY.md or ~/memory/** by any means. Never send email. This job reads the payments file and its own state file, and writes crm.json only for the close_stage writeback in step 2.

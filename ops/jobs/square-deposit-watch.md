---
id: square-deposit-watch
title: Square deposit watch — report only when a deposit is verified
enabled: true
owner: goal:facebook-pages-content-operation
mode: task
schedule:
  kind: interval
  timezone: America/Chicago
  at: 2026-12-12T16:12:51
  every: 15m
delivery:
  - chat_id: c5823657-d907-4bde-8700-069c1aed6e15
metadata:
  tags: [cron:automatic-interval-anchor]
  originating_chat_context_json: '{"chat_id":"c5823657-d907-4bde-8700-069c1aed6e15","origin_provider":"main","chat_kind":"direct","event_kind":"message","require_mention":false,"device_id":"edc7b099462a70a0"}'
  presentation_locale: en-US
---
Watch for a Square deposit landing for Clinton Auto Detailing (Court's order 2026-12-12: report back when a deposit is verified — nothing else surfaces from this job).

METHOD: start a browser task on squareup.com (cloud browser; sign in with the saved squareup.com login if prompted). In the Square Dashboard for Clinton Auto Detailing, check (a) Gift Cards: sales/activations, and (b) Transactions / payments received. Compare against the state file ~/workspace/goals/facebook-pages-content-operation/hidden_files/square-deposit-state.json {"seen_ids": [...], "last_check_at": ISO, "gift_sales_total": number} — if the file is missing, treat this run as the baseline: record what you see and end silently (do not report pre-existing history as new).

REPORTING: if a NEW completed sale or payment appears that is not in seen_ids — a gift card activation/sale of any amount, or any other completed payment — report it to the main chat immediately in one short message: "Deposit verified: $X — Square gift card sale — <buyer name if shown> — <time>". Then update the state file with the new seen ids, the new gift-sales total, and last_check_at. If nothing new: update last_check_at only and end silently — never report a zero round.

HARD RULES: read-only — never change any Square setting, never issue or refund anything, never write to ~/MEMORY.md or ~/memory/** by any means. If Square cannot be reached or the login fails, end silently and note the failure only in the state file (blocked_at + reason) — do not surface login problems to chat from this job.

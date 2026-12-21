---
id: org-checkin-daily
title: Org morning check-in sweep — manager layer
enabled: true
owner: goal:make-money
mode: task
schedule:
  kind: daily
  timezone: America/Chicago
  time: 07:45:00
delivery:
  - chat_id: c5823657-d907-4bde-8700-069c1aed6e15
metadata:
  tags: [cron:exact-time]
  originating_chat_context_json: '{"chat_id":"c5823657-d907-4bde-8700-069c1aed6e15","origin_provider":"main","chat_kind":"direct","event_kind":"message","require_mention":false,"device_id":"80b7c016e856cf40"}'
  presentation_locale: en-US
---
Run the SINCOR org morning check-in sweep under the manager layer (founder directives 2026-11-16 and 2026-11-23; spec: ~/workspace/org/MANAGER-LAYER.md).

1. Determine today's date in America/Chicago.
2. Department layer: department filings live in ~/workspace/org/reports/<YYYY-MM-DD>/, one file per department (match filenames case-insensitively against the 20 departments in ~/workspace/org/check-in-ledger.json's departments list). Count how many of the 20 filed for today.
3. Product layer: open ~/workspace/org/product-checkins/<YYYY-MM-DD>.md. For each product-line section (SEAL, A2A Marketplace, VENOM / ANTIVENOM, MCP Scanner, Observability & Audit SKUs, DeFi products P01–P26), note whether its status is FILED or still awaiting/MISSED. If the file does not exist, every line counts as not checked in.
4. Report to chat in at most 4 lines: departments filed today (n/20), product lines checked in (n/6 sections), and any department dark for 2+ straight days or any product line with no check-in named plainly. Zeros are reported as zeros.

Rules: the 2026-11-16 → 2026-11-22 AXM check-in bonus week is CLOSED — accrue nothing, never edit check-in-ledger.json, never pay out, never move tokens. This sweep verifies and reports only. Never write to ~/MEMORY.md or ~/memory/** by any means.

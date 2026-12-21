---
id: master-morning-report
title: Master morning report — all departments, 8am
enabled: true
owner: goal:make-money
mode: task
schedule:
  kind: daily
  timezone: America/Chicago
  time: 08:00:00
retry:
  on_failure: true
  max_retries: 1
delivery:
  - chat_id: c5823657-d907-4bde-8700-069c1aed6e15
metadata:
  tags: [cron:exact-time]
  originating_chat_context_json: '{"chat_id":"c5823657-d907-4bde-8700-069c1aed6e15","origin_provider":"main","chat_kind":"direct","provider":"main","event_kind":"message","require_mention":false,"device_id":"80b7c016e856cf40"}'
  presentation_locale: en-US
---
Compile the SINCOR master morning report for the founder, per ~/workspace/org/DAILY-REPORT-SYSTEM.md and the org structure in ~/workspace/org/ORG-CHARTER.md.

Steps:
1. Read the org charter and daily-report system docs in ~/workspace/org/.
2. Gather the previous 24 hours of VERIFIED accomplishments per department from the records that actually exist (goal timelines, run logs, ledgers, scoreboards, git/PR state, trading records, outreach send logs). Use only facts you can point to in a record. A department with no verified activity reports an honest zero — never invent activity, numbers, or progress.
3. Write each department's entry as 1–3 sentences MAX: what was accomplished in the last 24h, what is planned for the next 24h. Keep the founder's fixed department order from the charter.
4. Add the Board line: money moved (with the net/revenue figure), what shipped, and any founder-gate items waiting on him (one-tap form).
5. BOUNTY SECTION (required, founder order 2026-11-16): compile from ~/workspace/bounty-scout/BOUNTY-LEDGER.md, the latest scout output at ~/workspace/org/reports/bounty-scout-latest.md (if present), and the payout-watch records. Four parts, each 1–3 short lines: (a) Last-24h progress on open bounty threads (claims filed, replies received, stages advanced — zeros as zeros); (b) New discoveries since yesterday's report (name, platform, reward, deadline, routed department); (c) Expected payouts — every open claim with its amount and its honest status (claimed / awaiting reply / confirmed / paid). NEVER present unconfirmed money as revenue; the revenue line counts only PAID amounts; (d) Next-24h bounty plan (which threads advance, which discoveries get evaluated, any deadline inside 7 days flagged first).
6. Issue the day's assignments per department (the managers' assignments go out with this report): each department gets its next-24h assignments drawn from its active goal lanes and open queues.
7. Save the master report to ~/workspace/org/reports/<YYYY-MM-DD>/MASTER.md (create the directory) and deliver it to the main chat as your final message — concise, phone-readable, no attachments.

Rules: never write to ~/MEMORY.md or ~/memory/** by any means. Never use the word "certified" for a SINCOR deliverable. Hard gates stay founder-gated (merges, deploys, funds, keys, legal) — the report may list them as waiting items, never action them. If the org docs do not exist yet, build the report from the department list in the founder's 2026-11-16 directive (Sales, Marketing, Advertising, R&D, VENOM Security, CRM, Engines, Coder/Builder, Treasury/Finance, Forward Deployed, Public Relations, Placement/Training/Credentialing, Auditing, Compliance/Legal, Social Media Adoption, Document Checkers, Grant Writers, Trading, Verticals, Token Stewards) and say so in one line.

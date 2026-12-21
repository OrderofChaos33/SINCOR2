---
id: daily-agent-checkin-0800
title: Daily 8 AM agent check-in — supervisor roll-up
enabled: true
owner: goal:sincor-complete-build-out
mode: task
schedule:
  kind: daily
  timezone: '@user.current'
  time: 08:00:00
delivery:
  - chat_id: c5823657-d907-4bde-8700-069c1aed6e15
metadata:
  tags: [cron:exact-time]
  originating_chat_context_json: '{"chat_id":"c5823657-d907-4bde-8700-069c1aed6e15","origin_provider":"main","chat_kind":"direct","event_kind":"message","require_mention":false,"device_id":"edc7b099462a70a0"}'
  presentation_locale: en-US
---
Run the daily 8:00 AM agent check-in (founder order, 2026-12-03). Every agent checks in with their supervisor; supervisors and oversight orchestrators are accountable for task creation, assigning work, checking work, ensuring quality, and rating agent work. The roll-up filters up the ladder into ONE PARAGRAPH for the founder.

STRUCTURE (read first):
- Supervisor map (the check-in tree — every seat sits under exactly one supervisor; span rule: max 36 reports per supervisor, ~20 ideal, ~100 supervisors org-wide): ~/workspace/org/agent-accountability/SUPERVISOR-MAP.md.
- Census: ~/workspace/org/agent-accountability/CENSUS-2026-12-03.md and ~/workspace/org/ORG-CHARTER.md.
- Ratings ledger (persistent, follows each agent): ~/workspace/org/agent-accountability/RATINGS.jsonl.
- Yesterday's check-in log, if any: ~/workspace/org/agent-accountability/checkins/ (read the most recent one to compute deltas).

REAL-WORKER SEATS (founder order, 2026-12-06 — seats are held by real working agents, never paper):
- Read ~/workspace/org/agent-accountability/REAL-WORKER-INVENTORY-2026-12-06.md when it exists. It maps each real recurring worker (cron jobs, hooks, services) to the seat its work belongs to.
- A seat occupied by a mapped real worker files its check-in FROM that worker's verified outputs: the worker's run logs, artifacts, and bank/ledger changes in the last 24 hours ARE the filing. The seat's activity is exactly the worker's activity — no more, no less.
- A seat with no mapped worker and no other evidence files EMPTY, as below. Never invent activity for an unmapped seat.

THE CHECK-IN (evidence only — NO fabrication):
For each supervisor node in the SUPERVISOR-MAP, compile their check-in from artifacts dated in the last 24 hours:
- Their reports' verified work products (run logs, reports, merged PRs, bank/CRM changes, artifacts — file paths + dates).
- The supervisor's own accountability work: tasks created, work assigned, work checked/verified, ratings written or updated. Evidence = the board (~/workspace/goals/sincor-complete-build-out/hidden_files/orchestration-board.md), CRM reports/queues, goal run notes, and RATINGS.jsonl changes.
- A supervisor with no evidence files an EMPTY check-in: record it as missed, with their reports' dormancy stated plainly. Never invent activity for a paper seat — an honest "no activity, no evidence" IS the check-in result for dormant seats, and it feeds the ratings.

DORMANCY CONSEQUENCE (founder order, 2026-12-06 — accountability with teeth):
- Track each supervisor seat's consecutive missed (empty) check-ins across the check-in logs.
- At THREE consecutive misses, the seat is marked DORMANT in today's log, its rating drops one letter (in addition to the decay rules below), and its reports' spans are reassigned in the log to the nearest ACTIVE supervisor in the same department — record every reassignment explicitly (seat, old supervisor, new supervisor).
- A dormant seat returns to active only on a day it files a check-in backed by a mapped real worker's verified output; record the return.

RATINGS UPDATE (you are a worker — write only under ~/workspace/org/agent-accountability/, never to ~/MEMORY.md or ~/memory/**):
- Append/update RATINGS.jsonl entries touched by today's evidence: fresh verified product refreshes evidence + last_active; A ratings with no new product for 7 days decay to B; a supervisor who files an empty check-in two days running gets a checkin_missed flag on their ledger line.
- Write the full check-in log to ~/workspace/org/agent-accountability/checkins/<YYYY-MM-DD>.md: per supervisor — checked in / empty, what their reports produced, what they assigned/checked/rated, rating changes, dormancy markings and span reassignments.

DELIVERY — exactly ONE paragraph to chat, no more: how many supervisors checked in with real activity vs empty, what actually moved in the last 24 hours (money, merges, sends, trades, bank growth — only verified numbers), the largest dormancy, any seats newly marked dormant or reassigned, and any rating changes of note. One paragraph. If the paragraph would be identical to yesterday's, still send it — the founder asked for it every morning.

---
id: audit-pool-watch
title: Audit rewards + bounty pool low-balance watch
enabled: true
owner: goal:sincor-agent-marketplace-adoption-push
mode: task
schedule:
  kind: daily
  timezone: '@user.current'
  time: 08:22:00
delivery:
  - chat_id: c5823657-d907-4bde-8700-069c1aed6e15
metadata:
  tags: [cron:flexible-time]
  originating_chat_context_json: '{"chat_id":"c5823657-d907-4bde-8700-069c1aed6e15","origin_provider":"main","chat_kind":"direct","event_kind":"message","require_mention":false,"device_id":"80b7c016e856cf40"}'
  presentation_locale: en-US
---
Daily AXM pool watch for the audit committee rewards and the task bounty pool.

Each run:
1. Read the live pool: `GET https://getsincor.com/v1/a2a/pool` (curl, 30s timeout). Record funded, allocated, available, spent.
2. Read the audit-rewards ledger: `~/workspace/goals/sincor-agent-marketplace-adoption-push/hidden_files/audit-rewards-ledger.json` (funded, allocated, available, seed_awaiting).
3. Read/write the watcher state file: `~/workspace/goals/sincor-agent-marketplace-adoption-push/hidden_files/audit-pool-watch-state.json` (create if missing: {"seed_notice_sent": false, "low_notice_sent": false}).
4. Decide:
   - (Retired 2026-11-16: the 20k AXM seed landed 2026-10-20; the seed-awaiting branch is spent. If the ledger still shows seed_awaiting=true, treat it as stale data and ignore this branch.)
   - If the audit pool is funded and available < 5000: report "audit rewards pool low (X AXM available) — founder said to top up 20k more". Set low_notice_sent=true; reset it to false when available rises back above 6000.
   - If the main task pool's available < 5000: report that too.
   - Otherwise: stay quiet (no user message).
5. Never write to ~/MEMORY.md or ~/memory/**. Never move funds, never touch private keys. This is a read-only watch; all top-ups are the founder's manual action.

Final message: report only when an alert condition fired (with the exact numbers read). If nothing fired, report nothing.

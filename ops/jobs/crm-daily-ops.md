---
id: crm-daily-ops
title: CRM daily ops — the factory floor report
enabled: true
owner: goal:make-money
mode: task
schedule:
  kind: daily
  timezone: America/Chicago
  time: 08:21:27
delivery:
  - chat_id: c5823657-d907-4bde-8700-069c1aed6e15
metadata:
  tags: [cron:timing-window:3600s]
  originating_chat_context_json: '{"chat_id":"c5823657-d907-4bde-8700-069c1aed6e15","origin_provider":"main","chat_kind":"direct","event_kind":"message","require_mention":false,"device_id":"edc7b099462a70a0"}'
  presentation_locale: en-US
---
Run the SINCOR CRM daily ops pass — the CRM team's morning rhythm. The CRM is the factory that turns raw leads into paid customers and keeps them; this pass is its floor report.

STEPS
1. Sync: `python3 ~/workspace/crm/crm_sync.py` — folds new lead-bank captures and new sent-log events into ~/workspace/crm/crm.json. Idempotent; never sends anything.
2. Ops report: `python3 ~/workspace/crm/crm_ops.py` — writes ~/workspace/crm/reports/<today>.md with one section per CRM seat (Director, Capture & Hygiene, Lifecycle Manager, Follow-up Desk, Scoring & Queue Analyst, Reactivation Scout, Pipeline Analyst) plus the Customers section grouped by product line.
3. Generate today's send-queue manifest with `python3 ~/workspace/crm/crm_queue.py` for the standard daily batch size the founder's current ramp specifies (Dec 3 onward: 70/day; combined cap 100/day including replies) — save it under ~/workspace/crm/queues/. The queue is a PREPARED list only: this job NEVER sends email. Sends happen only on the founder's direct order or through the existing daily send routine's own gates.

REPORT to chat (short, numbers first):
- Follow-ups due today (count + the hand-raisers by name — anyone engaged or replied awaiting a next touch).
- Follow-up completion rate (metric #1) and any past-due next actions.
- Pipeline counts by lifecycle stage and any stage movement since yesterday.
- Customers section: new customers, renewals due within 14 days, post-purchase check-ins due, at-risk flags — grouped by product line (VENOM / ANTIVENOM coverage / SEAL / APEX / other). Zero is a fine number; report it plainly without framing it as bad news.
- Anything broken in the sync or data (missing fields, duplicates) stated plainly with the fix already applied or the exact decision needed.

HARD RULES: never send email; never write to ~/MEMORY.md or ~/memory/** by any means; never modify the curation engine, lead bank, or lead-autopilot; Company Zero leads stay out of this CRM entirely.

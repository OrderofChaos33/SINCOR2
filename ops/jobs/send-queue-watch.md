---
id: send-queue-watch
title: Send-queue watch — surface staged sends waiting on your tap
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
Send-queue watch (founder order 2026-12-05, after the Binul Dec 4 miss; tightened same day on his order to respond near-immediately and be persistent on money-path items; RECONCILED 2026-12-19 evening to the no-approval-gate order): staged sends no longer wait for Court's word — replies, closers, price answers, and negotiation replies execute under the send flow and are reported after. This watch now guards the two failure modes that remain: (A) the rare items whose sending would itself execute a legal signature/filing or move Court's money, staged with status "drafted-awaiting-court" — those ARE Court's one-tap asks and surface persistently until he acts; (B) ordinary staged entries that are past their scheduled send time and still unsent — those are STUCK sends, a pipeline failure, surfaced as a problem (never as an approval ask).

Queue file: ~/workspace/goals/make-money/hidden_files/send-queue.jsonl — one JSON object per line with fields id, to, subject, draft_path, attachment_path (optional), staged_at, surfaced_at (nullable), status (staged | drafted-awaiting-court | sent | withdrawn), resend_id (nullable), sent_at (nullable), note. An entry's note may name its scheduled send date (e.g. "Dec 20 second touch; send first under Dec 20 cap"); an entry is not due before that date.

Each run:
1. Read the queue file. An entry is OVERDUE when: (status "drafted-awaiting-court" AND staged_at more than 10 minutes old) OR (status "staged" AND its scheduled send date, if the note names one, is today or past AND staged_at is more than 1 hour old) — AND in both cases (surfaced_at is null OR surfaced_at is more than 30 minutes old). Read the entry's draft_path file so you can show Court the exact text.
2. Deliver to the main chat, one short message per overdue entry. For a "drafted-awaiting-court" entry: the recipient, the subject, the exact draft text, and that it is packaged for his one-word "send" (or "skip" to withdraw) because sending it would sign something legal or move his money. For a stuck "staged" entry: name it as a stuck send (recipient, subject, how long it has been staged past its send time) — a pipeline problem for the main agent to fix, NOT a request for Court's approval. Keep re-surfacing on later runs until the entry is sent or withdrawn — persistence is the point; do not stop after the first surface. This is a surface, not a send: NEVER send, reply, or forward any email from this job.
3. After surfacing an entry, update its surfaced_at in the queue file to the current time (edit the file in place, atomically: write a temp file and replace). Do not change any other field.
4. If nothing is overdue, end silently with no chat message. Do not report routine no-op runs.
5. If an entry's draft file is missing, or the queue file is unreadable, report that as a problem to the main chat once per run (do not spam it every 10 minutes; note it and the last-alert time inside the queue file's own header comment is not possible in JSONL, so keep a small state file ~/workspace/goals/make-money/hidden_files/send-queue-watch-state.json with last_alert_at per entry id).

Hard rules: never write to ~/MEMORY.md or ~/memory/** by any means. Never send email. Never modify the main lead bank, the Company Zero bank, the CRM, or any outreach pipeline. The send queue is the single source of truth for staged sends; any staged send found outside the queue (e.g. a draft file with no queue entry) gets added to the queue as staged with staged_at set to the draft file's mtime, then handled under the same rules.

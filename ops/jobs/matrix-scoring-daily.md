---
id: matrix-scoring-daily
title: Matrix scoring + accuracy pass + orphan reconciliation — daily 07:30
enabled: true
owner: goal:make-money
mode: task
schedule:
  kind: daily
  timezone: America/Chicago
  time: 07:30:00
timeout_secs: 3600
delivery:
  - chat_id: c5823657-d907-4bde-8700-069c1aed6e15
metadata:
  tags: [cron:exact-time]
  originating_chat_context_json: '{"chat_id":"c5823657-d907-4bde-8700-069c1aed6e15","origin_provider":"main","chat_kind":"direct","event_kind":"message","require_mention":false,"device_id":"edc7b099462a70a0"}'
  presentation_locale: en-US
---
Run the daily Matrix scoring + accuracy + orphan-reconciliation pass. Governing document: ~/workspace/org/MATRIX-RULES.md — read it first, every run; it wins over anything in this body. CRM schema reference: ~/workspace/crm/SCHEMA.md — read it before touching records so field names match the live schema. This job NEVER sends email.

DATA: ~/workspace/crm/crm.json (the records), ~/workspace/crm/reply-outcomes.jsonl and ~/workspace/goals/make-money/hidden_files/sent-log.jsonl (the send/reply logs). Work record by record; write crm.json back atomically (temp file, then replace), preserving every field you do not own.

STEP 1 — SCORE (rules §4). For every non-terminal CRM record, compute and write the corner-tab fields (rules §8): priority_score = U (urgency, 0–60) + I (importance/value, 0–25) + F (fit, 0–15), exactly per the §4 tables (reply waiting = U 60 and tier P0; follow-up bases Touch 2 = 18 … Touch 7 = 52; +2 per full day overdue, U capped at 59 for non-replies; +4 going cold; +8/+12 dated-window bonus only from a fact on the record; fresh Touch 1 = U 5; I from seniority/funding/live-product components; F = fit_score/26 × 10 rounded + the §4 segment bonus). priority_tier: P0 reply waiting / P1 overdue follow-ups / P2 due today / P3 new Touch 1s / P4 not yet due. urgency_reason: one plain line (e.g. "Touch 4, 3 days overdue"). score_confidence: FULL / PARTIAL / THIN per §4.4. HONESTY RULE (§4.4, non-negotiable): importance/value scores ONLY from data already on the record (title in the hook, funding signal, live-product signal, and the cached title_seniority / funding_signal / product_live_signal fields). Where data does not exist the component is unknown = 0, neutral — never invented, never pattern-guessed, never inferred from an email address or company name. Declines and opt-outs are never scored (terminal, §2 rule 4).

STEP 2 — ACCURACY PASS (rules §9). Compare every active record's score inputs against the CRM record and both logs, and correct before finishing: stale urgency reasons (a touch marked overdue that was in fact sent), touches already sent still queued as due, replies already answered still showing as waiting, wrong next_touch_* values. Stamp score_verified_at = now (America/Chicago) on every record you verified. A record you could not verify keeps its old stamp — it displays stale and cannot be selected for a send; that is correct behavior, not an error to paper over.

STEP 3 — ORPHAN RECONCILIATION (rules §3). Cross-check both send logs against the records: any lead with a logged send and NO next_touch_number / next_touch_date / next_touch_lane and NO terminal state (replied, declined, opted out, breakup-complete, cold storage) is an ORPHAN. For each orphan: schedule its next touch from its last actual send date under the §2 spacing (touches at Day 0/2/5/9/14/21/28 from the previous touch), write next_touch_number, next_touch_date, and next_touch_lane (warm) onto the record, and count it. Orphan target: zero, every day.

REPORT: one short summary — records scored, accuracy corrections made (count by kind), orphans found and fixed (count; name any orphan you could not fix, with the reason). If a rule in MATRIX-RULES.md cannot be executed as written against the live CRM schema, report that precisely instead of improvising a field or a meaning.

HARD RULES: never write to ~/MEMORY.md or ~/memory/** by any means. Never send email. Never change prices, lifecycle rules, or the rules file itself.

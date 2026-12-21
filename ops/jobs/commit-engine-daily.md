---
id: commit-engine-daily
title: Commit engine — daily 09:00, 10 quality commits
enabled: true
owner: goal:sincor-complete-build-out
mode: task
schedule:
  kind: daily
  timezone: America/Chicago
  time: 09:07:28
delivery:
  - chat_id: c5823657-d907-4bde-8700-069c1aed6e15
metadata:
  tags: [cron:timing-window:3600s]
  originating_chat_context_json: '{"chat_id":"c5823657-d907-4bde-8700-069c1aed6e15","origin_provider":"main","chat_kind":"direct","event_kind":"message","require_mention":false,"device":"app-audio","device_id":"edc7b099462a70a0","voice_call_id":"C425B778-528A-40EC-8F1E-01A0914A9D67"}'
  presentation_locale: en-US
---
Run today's commit-engine batch under THE LOOP (spec: ~/workspace/org/REVIEW-FIX-LOOP.md — read it first, every run). Target: 10 quality commits to the SINCOR2 repo, branch-level only on xioix/ branches; never push, never merge, never touch main — merges are the founder's tap. Work the scope order from the Loop spec and ~/workspace/org/loop-state/: open findings severity-first, then queued scopes. Every commit: scoped change, tests green, a regression test per fix that fails on the old code, independent review, fix, re-review by a different reviewer; a scope is cleared only on zero findings plus green tests. Update ~/workspace/org/loop-state/ per scope and REPO-HEALTH.md (full-suite counts, open findings by severity, pip-audit count, forge status). If a scope needs a founder decision (pricing, business-model, legal), do not decide it — package it in the report as a one-line decision with the exact tradeoff. Write the batch report to ~/workspace/org/reports/YYYY-MM-DD/COMMIT-ENGINE.md and deliver a short summary to chat: commits landed, scopes cleared, anything packaged for the founder. Never write to ~/MEMORY.md or ~/memory/** by any means.

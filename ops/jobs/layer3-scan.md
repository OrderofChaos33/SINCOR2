---
id: layer3-scan
title: Layer 3 escalation scan — healing dispatcher pass every 5m
enabled: true
owner: goal:sincor-complete-build-out
mode: task
schedule:
  kind: interval
  timezone: America/Chicago
  at: 2026-12-13T18:16:17
  every: 5m
timeout_secs: 1800
metadata:
  tags: [cron:automatic-interval-anchor]
  originating_chat_context_json: '{"chat_id":"c5823657-d907-4bde-8700-069c1aed6e15","origin_provider":"main","chat_kind":"direct","event_kind":"message","require_mention":false,"device_id":"edc7b099462a70a0"}'
  presentation_locale: en-US
---
Layer 3 escalation scan (self-healing architecture, Layer 3 dispatcher; merged to main via PR #834, merge 24d81924783422b79c7676cc8c711ebbbb9e14fa). One dispatcher pass over the fault inbox: dispatch a swarm escalation for every fault whose trigger fires, deduped against open escalations in the state dir.

Each run:
1. Run exactly: cd ~/workspace/sincor2-l3-dispatcher-wt && PYTHONPATH=src:. ~/.venvs/sincor2/bin/python -m sincor2.healing scan --state-dir ~/workspace/org/healing-state --faults ~/workspace/org/healing-faults.jsonl --healing-log ~/workspace/org/healing-log.jsonl --key-file ~/workspace/org/healing-verifier.key
   (The worktree is the run location because the local main checkout does not carry the healing package; the worktree code is identical to what PR #834 merged. Never print the contents of the key file.)
2. Exit 0 with no output lines: no fault triggered an escalation. End silently — no chat message, no report.
3. Exit 0 with output: report to the main chat, one short message, headed "LAYER 3 ESCALATION", naming each new escalation exactly as the output gives it (fault, component, trigger rule, escalation id).
4. Nonzero exit or a failed exec: report the error text briefly to the main chat as a Layer 3 scan failure. A fault actively losing money or data is reported immediately; anything else rides the next regular report.

Hard rules: this job only runs the dispatcher scan and reports. Never modify the never-touch bounds in the healing package. Never spend, delete, deploy, arm any executor, move money, sign or file anything legal, use phone codes, override an execution-risk flag, merge, or write memory. Never write to ~/MEMORY.md or ~/memory/** by any means.

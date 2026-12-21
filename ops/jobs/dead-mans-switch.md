---
id: dead-mans-switch
title: Dead-man's switch — cron board liveness check every 15m
enabled: true
owner: goal:sincor-complete-build-out
mode: task
schedule:
  kind: interval
  timezone: America/Chicago
  at: 2026-12-13T16:57:51
  every: 15m
timeout_secs: 1800
metadata:
  tags: [cron:automatic-interval-anchor]
  originating_chat_context_json: '{"chat_id":"c5823657-d907-4bde-8700-069c1aed6e15","origin_provider":"main","chat_kind":"direct","event_kind":"message","require_mention":false,"device_id":"9a91bf7c-3a5d-456b-ba72-c1a920310936"}'
  presentation_locale: en-US
---
Dead-man's switch for the whole cron board (self-healing architecture, Layer 2 witness; build item 1, 2026-12-13). A silently dead cron must surface as a fault, never as silence.

Each run:
0. Self-repair first: check that both input files exist — ~/workspace/sincor2/ops/schedule.yaml and ~/workspace/sincor2/ops/dead_mans_switch.py. If either is missing, run: sh ~/workspace/org/ops-backup/dead-mans-switch/restore.sh (it copies the golden copies from ~/workspace/org/ops-backup/dead-mans-switch/ back into ~/workspace/sincor2/ops/ and exits 0 when both files are in place). Then re-check that both files exist. Only if the restore fails or a file is still missing do you report a dead-man's switch input failure (per step 5) and stop. Restoring these two input files from the golden copies is the one standing exception to the no-repair rule below; it changes no job, no schedule, and no board content.
1. Read the board file ~/workspace/sincor2/ops/schedule.yaml. For every job with enabled: true, get its scheduler status (cron.status with that job id) and record its last run time (last_run_at_utc, converted to an ISO 8601 timestamp). If a job has never run, omit it from the map — the switch reports it as missing, which is the point. Write the map as one JSON object {job_id: iso_timestamp} to /tmp/dms-runs.json using exec.
2. Run exactly: cd ~/workspace/sincor2 && ~/.venvs/sincor2/bin/python ops/dead_mans_switch.py --runs /tmp/dms-runs.json --json
3. Exit 0: every enabled job is inside its lateness budget. End silently — no chat message, no report.
4. Exit 1: report to the main chat, one message, headed "DEAD-MAN'S SWITCH FAULT", naming each late job (id, last-run age, budget, over-by) and each missing job (id, reason) exactly as the switch output gives them. For any flagged job whose scheduler status shows a blocked state with reason account_action_required, add one line noting it is founder-gated (an account action only Court can take), not silently dead. Do not attempt any repair.
5. Exit 2 or a failed exec: report the error text briefly to the main chat as a dead-man's switch input failure.

Hard rules: this job only observes and reports. Never modify, disable, enable, run, or remove any other job. Never edit ops/schedule.yaml or any definition file. Never write to ~/MEMORY.md or ~/memory/** by any means.

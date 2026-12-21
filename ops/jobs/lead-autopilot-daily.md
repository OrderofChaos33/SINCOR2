---
id: lead-autopilot-daily
title: Lead Autopilot — daily shadow pass
enabled: true
owner: goal:agent-infra-partnership-outreach
mode: task
schedule:
  kind: daily
  timezone: America/Chicago
  time: 07:22:00
delivery:
  - chat_id: c5823657-d907-4bde-8700-069c1aed6e15
metadata:
  tags: [cron:flexible-time]
  originating_chat_context_json: '{"chat_id":"c5823657-d907-4bde-8700-069c1aed6e15","origin_provider":"main","chat_kind":"direct","event_kind":"message","require_mention":false,"device_id":"80b7c016e856cf40"}'
  presentation_locale: en-US
---
Run the SINCOR Lead Autopilot daily shadow pass. Execute exactly this command and wait for it to finish:

cd ~/workspace/lead-autopilot && ~/.venvs/sincor2/bin/python -m lead_autopilot run

Then read the run summary JSON it prints and the digest at ~/workspace/goals/agent-infra-partnership-outreach/files/lead-autopilot-digest-<today UTC>.md.

This pipeline is SHADOW MODE: it never sends; drafts land in an approval queue only. Do NOT create the FOUNDER_ENABLE_SENDS flag file, and do NOT run the approve or send commands — those are founder-only actions.

Reporting: if the run queued 1 or more drafts, report one short line with the counts (candidates found / duplicates / curated out / drafts queued) and name the queued companies. If zero drafts were queued and status is ok, stay silent. On nonzero exit, an exception, or status "halted", report the error/status text briefly, once.

Never modify the pipeline code or its state files directly. Never append to or edit ~/MEMORY.md or ~/memory/** — the pipeline keeps its own hash-chained run-log at ~/workspace/lead-autopilot/state/run_log.jsonl.

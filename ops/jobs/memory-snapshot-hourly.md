---
id: memory-snapshot-hourly
title: Hourly memory snapshot
enabled: true
owner: goal:memory-log-protection-and-daily-snapshots
mode: task
schedule:
  kind: interval
  timezone: America/Chicago
  at: 2026-12-10T19:09:05
  every: 1h
delivery:
  - chat_id: c5823657-d907-4bde-8700-069c1aed6e15
metadata:
  tags: [cron:automatic-interval-anchor]
  originating_chat_context_json: '{"chat_id":"c5823657-d907-4bde-8700-069c1aed6e15","origin_provider":"main","chat_kind":"direct","event_kind":"message","require_mention":false,"device_id":"edc7b099462a70a0"}'
  presentation_locale: en-US
---
Snapshot the agent's memory files for disaster recovery (founder order 2026-12-10: zero tolerance for lost data — the daily snapshot alone leaves too wide a window). Run exactly these shell commands via exec:

mkdir -p ~/workspace/memory-snapshots && tar -czf ~/workspace/memory-snapshots/memory-hourly-$(date +%F-%H%M).tar.gz -C ~ MEMORY.md memory/ && ls -t ~/workspace/memory-snapshots/memory-hourly-*.tar.gz | tail -n +49 | xargs -r rm --

Then verify the newest hourly snapshot lists MEMORY.md (tar -tzf <newest> | head -3). Keep the newest 48 hourly snapshots; older ones are deleted by the command above. On success stay silent. On any failure (tar error, verify failure), report the error text briefly. Never modify anything outside ~/workspace/memory-snapshots. NEVER write to ~/MEMORY.md or ~/memory/** by any means — this job only reads them into the tarball.

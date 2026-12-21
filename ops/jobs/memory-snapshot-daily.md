---
id: memory-snapshot-daily
title: Daily memory snapshot
enabled: true
owner: goal:memory-log-protection-and-daily-snapshots
mode: task
schedule:
  kind: daily
  timezone: America/Chicago
  time: 03:00:00
delivery:
  - chat_id: c5823657-d907-4bde-8700-069c1aed6e15
metadata:
  originating_chat_context_json: '{"chat_id":"c5823657-d907-4bde-8700-069c1aed6e15","origin_provider":"main","chat_kind":"direct","provider":"main","event_kind":"message","require_mention":false,"device_id":"80b7c016e856cf40"}'
  presentation_locale: en-US
---
Snapshot the agent's memory files for disaster recovery. Run exactly these shell commands via exec:

mkdir -p ~/workspace/memory-snapshots && tar -czf ~/workspace/memory-snapshots/memory-$(date +%F).tar.gz -C ~ MEMORY.md memory/ && ls -t ~/workspace/memory-snapshots/memory-*.tar.gz | tail -n +31 | xargs -r rm --

Then verify the newest snapshot lists MEMORY.md (tar -tzf <newest> | head -3). Keep the newest 30 snapshots; older ones are deleted by the command above. On success stay silent. On any failure (tar error, verify failure), report the error text briefly. Never modify anything outside ~/workspace/memory-snapshots.

Verification step (after the snapshot is written): list the new tarball (tar -tzf) and confirm it contains MEMORY.md and today's dated log. Once a week, on Mondays, additionally extract the newest tarball to a temp directory and diff its MEMORY.md against the live file — the diff should show only lines added since the snapshot. If the tarball is unreadable or incomplete, or the Monday restore-test diff fails, report the failure to chat the same morning: a snapshot that has never been restore-tested is not a recovery layer.

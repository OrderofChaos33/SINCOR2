---
id: memory-integrity-watch
title: Memory integrity watch — deletion alarm
enabled: true
owner: goal:memory-log-protection-and-daily-snapshots
mode: task
schedule:
  kind: interval
  timezone: America/Chicago
  at: 2026-12-10T18:27:51
  every: 15m
delivery:
  - chat_id: c5823657-d907-4bde-8700-069c1aed6e15
metadata:
  tags: [cron:automatic-interval-anchor]
  originating_chat_context_json: '{"chat_id":"c5823657-d907-4bde-8700-069c1aed6e15","origin_provider":"main","chat_kind":"direct","event_kind":"message","require_mention":false,"device_id":"edc7b099462a70a0"}'
  presentation_locale: en-US
---
Memory integrity watch (founder order 2026-12-10: zero tolerance for lost data). READ-ONLY check — you never modify any memory file.

1. Find the newest snapshot in ~/workspace/memory-snapshots/ (prefer the newest memory-hourly-*.tar.gz, else the newest memory-*.tar.gz). Extract ONLY its MEMORY.md to a temp dir (mktemp -d) and run a full diff against the live ~/MEMORY.md.
2. Triage every removed (<) line: a removed line is a DELETION ALARM unless it is clearly a supersession or merge whose content survives elsewhere in the live file (search the live file for its distinctive phrases/IDs before judging).
3. If any live content was deleted with no surviving replacement: report to the main chat immediately — name each deleted bullet by its opening words, the snapshot you compared against, and the bullet counts (snapshot vs live). Do NOT restore anything yourself; the main agent restores.
3b. On every DELETION ALARM, also identify the responsible run: query the read-only records with muse.db — SELECT run_id, started_at, finished_at FROM self_improvement.runs WHERE objective_id = 'memory' AND finished_at is within the window between the snapshot's time and now, most recent first — and name the matching run_id and its finish time (America/Chicago) in the alarm report as the attributed cause. (Established 2026-12-11: the platform's hourly memory-upkeep objective is the deleter; its run finish times match strike times exactly.) If no run matches the window, say so in the report instead of guessing.
4. If the diff shows only additions, or removals whose content verifiably survives in merged/superseding bullets, end silently.
5. Clean up the temp dir when done.

HARD RULES: never write to ~/MEMORY.md or ~/memory/** by any means — no shell echo/sed/append/redirect, no file-tool writes. Never modify anything outside your temp dir.

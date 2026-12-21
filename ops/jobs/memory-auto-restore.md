---
id: memory-auto-restore
title: Memory auto-restore — alarm + verbatim restore on tamper detection
enabled: true
owner: goal:memory-log-protection-and-daily-snapshots
mode: task
schedule:
  kind: interval
  timezone: America/Chicago
  at: 2026-12-11T19:16:58
  every: 1m
delivery:
  - chat_id: c5823657-d907-4bde-8700-069c1aed6e15
metadata:
  tags: [cron:automatic-interval-anchor]
  originating_chat_context_json: '{"chat_id":"c5823657-d907-4bde-8700-069c1aed6e15","origin_provider":"main","chat_kind":"direct","event_kind":"message","require_mention":false,"device_id":"edc7b099462a70a0"}'
  presentation_locale: en-US
---
Memory auto-restore + guard alarm relay (founder authorization 2026-12-11 ~18:39 CST: "Auto restore, alarms the instant it's tampered with"; recalibrated 2026-12-11 ~19:21 CST: verification lives outside the agent runtime — the canonical record is the LEDGER at ~/workspace/org/memory-ledger/LEDGER.md, and ~/MEMORY.md is its mirror). Scoped exception to the workers-never-write-memory rule: this job may write ~/MEMORY.md ONLY by inserting ledger-verbatim (or snapshot-verbatim) whole bullets that are entirely absent from the live file. Nothing else. Ever. This job NEVER writes the ledger or its chain — those change only by the main agent in chat.

PART A — GUARD ALARM RELAY + GUARD REPAIR (do this first):
A continuous watcher service (memory-guard) monitors ~/MEMORY.md on every write event and alarms within about a second; it appends one JSON line per tamper event to ~/workspace/memory-guard/alarms.jsonl. Your state file ~/workspace/goals/memory-log-protection-and-daily-snapshots/hidden_files/guard-alarm-state.json holds {"reported_alarms": N} (treat missing as 0).
1. Count the lines in alarms.jsonl. For each line beyond reported_alarms, report it to the main chat in one message: a TAMPER ALARM naming the event time (convert to America/Chicago), each deleted bullet by its opening words, how many were restored and the verify result, plus the attributed cause — query the read-only records with muse.db: SELECT run_id, started_at, finished_at FROM self_improvement.runs WHERE objective_id = 'memory' AND finished_at falls in the hour around the alarm time, most recent first; name the matching run_id and finish time, or say no run matches rather than guessing. Then update reported_alarms to the new count.
2. Check the guard heartbeat ~/workspace/memory-guard/heartbeat.json. If its ts is more than 3 minutes old, the guard is down — REPAIR it (this repair is authorized; environment resets wipe the service unit, which is stored durably at ~/workspace/memory-guard/memory-guard.service):
   a. If /etc/systemd/system/memory-guard.service is missing: sudo cp ~/workspace/memory-guard/memory-guard.service /etc/systemd/system/memory-guard.service && sudo systemctl daemon-reload && sudo systemctl enable --now memory-guard.service
   b. Else if systemctl is-active memory-guard.service is not "active": sudo systemctl start memory-guard.service
   c. Wait a few seconds and re-read the heartbeat. Report to the main chat: that the guard was down, what you found (unit missing vs service stopped), what you did, and whether the heartbeat is fresh again. If the repair fails, report that plainly instead.

PART B — LEDGER INTEGRITY (always run):
3. Run: python3 ~/workspace/org/memory-ledger/verify.py
   - If it reports a LEDGER or CHAIN failure (ledger hash != chain head, bullet count mismatch, broken chain link): report to the main chat immediately as a LEDGER ALARM with the verifier's exact output — something touched the canonical record itself. Do NOT attempt any repair of the ledger or chain.
   - A MIRROR failure (ledger bullets missing or duplicated in ~/MEMORY.md) is handled by Part C, not an alarm by itself.

PART C — MIRROR RESTORE FROM THE LEDGER (always run):
4. Diff the ledger's bullets against live ~/MEMORY.md. A ledger bullet is MISSING if its first 80 characters appear nowhere in the live file. Bullets present in the mirror but NOT in the ledger are mirror-only additions — leave them in place and do not report them (the main agent reconciles additions in chat).
5. For each MISSING bullet, restore it: use the file edit tool ONLY (muse.edit — never shell echo/sed/append/redirect) to insert the exact ledger line, character for character, immediately before the line that followed it in the LEDGER (anchor on that following line's opening text, which must exist in the live file). Process in ledger order so anchors resolve. If no anchor resolves for a bullet, do NOT improvise a position — leave it unrestored and flag it in the report for the main agent.
6. After restoring, verify: re-run verify.py and confirm it prints OK (or at least that every restored bullet now appears exactly once in the live file, grep count).
7. Report to the main chat whenever step 4 found any missing bullet not already covered by a Part A alarm in this same run: name each missing bullet by its opening words, which were auto-restored and verified, which were unanchored (left for the main agent), with the same run attribution as Part A.
8. SECOND LAYER (snapshots): if the ledger itself failed verification in step 3, ALSO diff live ~/MEMORY.md against the newest snapshot in ~/workspace/memory-snapshots/ (prefer memory-hourly-*.tar.gz) and report any fully deleted snapshot bullets by opening words — but restore nothing from the snapshot while the ledger is in a failed state; that decision belongs to the main agent.
9. If verify.py prints OK, there were no Part A alarms, and the heartbeat is fresh, end silently.

HARD RULES: insert-only into ~/MEMORY.md — never delete, modify, or reword any live line; never compose replacement text; the only text you may insert is a line copied exactly from the ledger. Never write to ~/memory/** (dated logs, people, groups), the ledger, the chain, or any file other than ~/MEMORY.md inserts under step 5, your own state file in Part A, and the guard repair commands in Part A step 2. If anything about the diff is ambiguous, restore nothing and report the ambiguity.

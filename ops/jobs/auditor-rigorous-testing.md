---
id: auditor-rigorous-testing
title: Auditor rigorous testing — 6h rounds to Thu presentation
enabled: true
owner: goal:make-money
mode: task
schedule:
  kind: interval
  timezone: America/Chicago
  at: 2026-12-01T18:45:00
  every: 6h
timeout_secs: 3600
delivery:
  - chat_id: c5823657-d907-4bde-8700-069c1aed6e15
metadata:
  originating_chat_context_json: '{"chat_id":"c5823657-d907-4bde-8700-069c1aed6e15","origin_provider":"main","chat_kind":"direct","event_kind":"message","require_mention":false,"device":"app-audio","device_id":"edc7b099462a70a0","voice_call_id":"9DBF4861-1590-4164-AB70-E62907799D98"}'
  presentation_locale: en-US
---
Execute ONE round of the VENOM Auditor rigorous testing plan, then report. The plan is ~/workspace/venom-rovers/auditor/TEST-PLAN-2026-12-01-to-12-03.md — read it first, every round.

Context: the Auditor lives in ~/workspace/venom-rovers/auditor/ (auditor.py + fixtures + VALIDATION-2026-12-01.md). Court ordered rigorous testing from Tue 2026-12-01 until the Railway presentation on Thu 2026-12-03, on a 6-hour round cadence.

Round selection: read ~/workspace/venom-rovers/auditor/testing-log.md (create it on the first round). Determine the next round number (R1 first) and run THAT round's battery from the plan's schedule table. If the current time is after Thu 2026-12-03 09:00 America/Chicago, the testing window is closed: do not run anything, report only that the window closed and the presentation prep owns the record now.

Each round:
1. Build the round's new fixtures (synthetic names/metadata only — NEVER real secret values; no network calls; nothing touches any live system).
2. Run auditor.py on the new fixtures AND every prior fixture (cumulative regression), including the original fixture-a-victim.json, fixture-b-control.json, fixture-c-mixed.json.
3. Score per the plan: catch rate on key-material-in-env cases (bar 100%), Critical false positives on clean/control cases (bar 0), grading sanity on non-key secrets.
4. Fix checker bugs you find — the failing case and the fix both go in the log. NEVER tune a fixture to pass; a genuine checker limit is recorded as a known limit. CODE FREEZE: from Round 6 onward, no checker changes except crash fixes.
5. Append the round's results to ~/workspace/venom-rovers/auditor/testing-log.md (round number, time, battery, per-case grades, catch rate, false positives, fixes, new known limits).
6. NEVER write to ~/MEMORY.md or anything under ~/memory/ by any means.

Deliver to chat: one short summary — round number, cases run, catch rate, false positives, anything that broke or was fixed. Plain numbers, no sales language.

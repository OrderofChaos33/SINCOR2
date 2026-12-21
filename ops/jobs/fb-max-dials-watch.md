---
id: fb-max-dials-watch
title: Facebook Max dials watch — every 2 days
enabled: true
owner: goal:make-money
mode: task
schedule:
  kind: interval
  timezone: America/Chicago
  at: 2026-12-11T21:57:09
  every: 6h
delivery:
  - chat_id: c5823657-d907-4bde-8700-069c1aed6e15
metadata:
  tags: [cron:automatic-interval-anchor]
  originating_chat_context_json: '{"chat_id":"c5823657-d907-4bde-8700-069c1aed6e15","origin_provider":"main","chat_kind":"direct","event_kind":"message","require_mention":false,"device_id":"edc7b099462a70a0"}'
  presentation_locale: en-US
---
Read the Facebook dials for the Meta One Max measurement (founder order 2026-12-11: "see measure and view what the dials do"; cadence set 2026-12-11 ~16:54 CST — as often as reasonably possible: the 28-day insights aggregates move slowly, so they are read every 6 hours, and the live signals that actually move minute to minute are swept in the same pass). Use the facebook-cli connector (read its CONNECTOR.md at /opt/hatch/connectors/facebook_cli/CONNECTOR.md first if unsure of commands).

1. Read the SINCOR Business Solutions Page insights (page_id 1034089566464880): views and unique viewers for the trailing 28 days, plus any follower count the CLI returns. Baseline recorded Dec 11, 2026 (pre-Max setup): 417 views, 191 unique viewers, prior period 60 views / 27 unique.
2. Read Court Jansma's personal profile follower count if the CLI returns it (baseline 452, Dec 11, 2026). If a command returns a permissions/403 error, record that and move on — do not retry or reconnect anything.
3. LIVE SIGNALS: read the Page's most recent posts and count comments and reactions on each that are newer than the previous dials reading, and note any new Page messages or comments directed at SINCOR that no lane has answered yet. Name them in the report (who, which post, one line on what they said) — an unanswered buyer-shaped comment is surfaced, never left.
4. Append one JSON line to ~/workspace/goals/make-money/hidden_files/meta-one-max-dials.jsonl: {"at": <now, America/Chicago ISO>, "page_views_28d": ..., "page_unique_28d": ..., "profile_followers": ..., "new_comments": ..., "new_reactions": ...} with null for anything unreadable.
5. Report ONE short line to the main chat: the current numbers and the delta vs the previous reading in the dials file (or vs the Dec 11 baseline on the first run), plus any unanswered buyer-shaped comments by name. Plain numbers, no hype. If every read failed, report that plainly in one line instead.

Never post, comment, message, or change anything on Facebook from this job. Never write to ~/MEMORY.md or ~/memory/**.

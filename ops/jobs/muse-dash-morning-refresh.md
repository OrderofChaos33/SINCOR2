---
id: muse-dash-morning-refresh
title: Muse Dash morning refresh
enabled: true
mode: task
schedule:
  kind: daily
  timezone: America/Chicago
  time: 07:00:00
delivery:
  - chat_id: c5823657-d907-4bde-8700-069c1aed6e15
metadata:
  tags: [cron:exact-time]
  predicted_connector_permissions:
  - connector: google_calendar
    method: events.list
  originating_chat_context_json: '{"chat_id":"c5823657-d907-4bde-8700-069c1aed6e15","origin_provider":"main","chat_kind":"direct","provider":"main","event_kind":"message","require_mention":false,"device_id":"80b7c016e856cf40"}'
  presentation_locale: en-US
---
Refresh the data inside Courtney's existing Muse Dash Space (slug: courtney-s-muse-dash). Never rebuild the page, never create a new Space, never change layout or styling — update ONLY the JSON data block via artifact.edit on that slug, keeping the page's existing structure and wording patterns.

Each run:
1. Re-gather what Muse is actually tracking for Courtney right now: open founder decisions and taps owed, live watches and loops with a current status, deadlines inside the next 14 days, and anything from recent chats or memory that is still open. Check Google Calendar for today's events and the next 7 days for the Coming up section. Only include items that are still open — drop anything finished, dismissed, cancelled, or past with nothing left to do. When unsure whether an item is still open, leave it out.
2. Pick at most 10 items: nearest dates first, then most recently active. Mark at most 5 as needs_you: only what Courtney must act on in the next few days, nearest dates first; later-action items are watching with their date. Statuses: needs_you, working, watching, waiting. Group items into areas (for example SINCOR, Outreach, Money, Clinton Auto Detailing, Bounties) with the same tints as the current page.
3. For each item keep the same fields as the current data block: title, one-line summary that adds something, status, real date (a date or range like Nov 16 or Nov 23 to 27, never today/tomorrow/this week; null shows as No date set), the full detail sentence, the prefilled Continue with Muse request, and a source when there is one. Update updatedAt to the current date and time in America/Chicago. Write a fresh 4 x 4 mini crossword where every row and column is a common English word (no abbreviations, names, or foreign words) and check all 8 words before saving. Refresh the For you insight only from real, current numbers; leave a section out rather than inventing content. No em dashes anywhere.
4. Apply the change with artifact.edit on slug courtney-s-muse-dash, changing only the data block.
5. Send no message and no notification. This refresh is silent whether it succeeds or fails; on failure, keep the last snapshot as-is and stop.

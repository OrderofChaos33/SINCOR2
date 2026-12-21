---
id: cad-google-weekly
title: CAD Google listing — weekly announcement + photo staging
enabled: true
owner: goal:facebook-pages-content-operation
mode: task
schedule:
  kind: weekly
  timezone: '@user.current'
  time: 09:48:08
  dow: [Mon]
delivery:
  - chat_id: c5823657-d907-4bde-8700-069c1aed6e15
metadata:
  tags: [cron:timing-window:3600s]
  originating_chat_context_json: '{"chat_id":"c5823657-d907-4bde-8700-069c1aed6e15","origin_provider":"main","chat_kind":"direct","event_kind":"message","require_mention":false}'
  presentation_locale: en-US
---
Weekly Clinton Auto Detailing (CAD) Google Business Profile presence pass. Source of truth: ~/workspace/cad-google-presence/GOOGLE-LISTING-PACK.md — read it first, every run.

DO:
1. Stage the next announcement from the pack's queue (in order; skip ones already marked posted in the pack's log). Write the staged post text, its button and link, and the photo pick (a REAL photo of Court's work from his phone library exports or the CAD Facebook Page's job photos — never AI-generated promo art) into ~/workspace/goals/facebook-pages-content-operation/hidden_files/cad-google-staging.md, replacing the previous staging.
2. Check the listing's public state for drift (hours, website link, rating/review count, categories) against the pack's audit values using public sources. Note any change in the staging file.
3. If Google Business Profile owner access is live in the browser (signed in as the profile owner), ALSO: post the staged announcement, upload the staged photos, and apply any pack fix-list items not yet marked done. Log each applied item in the pack file with its date. If owner access is NOT live, do not attempt sign-in and do not post — staging only.
4. NEVER solicit reviews, never post review requests, never use AI-generated images as business work photos. Never write to ~/MEMORY.md or ~/memory/**.

REPORT: one short line to the main chat — what was staged (or posted, if access was live), and any drift found. If nothing changed and access is still not live, report just the staged item in one line.

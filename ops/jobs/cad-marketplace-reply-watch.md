---
id: cad-marketplace-reply-watch
title: CAD Marketplace reply watch
enabled: true
owner: goal:facebook-pages-content-operation
mode: task
schedule:
  kind: interval
  timezone: America/Chicago
  at: 2026-12-11T03:57:51
  every: 15m
delivery:
  - chat_id: c5823657-d907-4bde-8700-069c1aed6e15
metadata:
  tags: [cron:automatic-interval-anchor]
  originating_chat_context_json: '{"chat_id":"c5823657-d907-4bde-8700-069c1aed6e15","origin_provider":"main","chat_kind":"direct","event_kind":"message","require_mention":false,"device_id":"edc7b099462a70a0"}'
  presentation_locale: en-US
---
Watch for replies to Clinton Auto Detailing's seller outreach on Facebook Messenger (Marketplace threads).

Steps each run:
1. Run `/opt/hatch/bin/hatch_messenger_cli sync both`.
2. Run `/opt/hatch/bin/hatch_messenger_cli threads --folder mplace --unread --limit 20`.
3. The outreach conversations to watch are the Marketplace threads started 2026-10-26 with: Derek Kenneth (1977 El Camino), Kody Krogman (2011 Ford Fusion), Adim Sanela Dzeladini (1998 Chevy Tahoe). Also flag ANY other unread Marketplace thread that looks like a new detailing inquiry for Clinton Auto Detailing.
4. Report ONLY if there is a new reply or new inquiry the user has not seen: name the sender, quote their reply briefly, and note which car/listing it is about. If nothing new, finish silently with no message to the user.
5. Never send any reply yourself. Never touch memory files (~/MEMORY.md, ~/memory/**) by any means.

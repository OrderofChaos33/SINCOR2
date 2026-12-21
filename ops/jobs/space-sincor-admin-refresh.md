---
id: space-sincor-admin-refresh
enabled: true
owner: space:sincor-admin
execution:
  kind: space_action
  slug: sincor-admin
  action: refreshSnapshot
  args: {}
mode: task
schedule:
  kind: interval
  timezone: America/Chicago
  at: 2026-12-01T23:53:09
  every: 30m
metadata:
  tags: [cron:automatic-interval-anchor]
  originating_chat_context_json: '{"chat_id":"c5823657-d907-4bde-8700-069c1aed6e15","origin_provider":"main","chat_kind":"direct","event_kind":"message","require_mention":false,"device_id":"edc7b099462a70a0"}'
  presentation_locale: en-US
---
Invoke the web artifact's published scheduled action and retain its run history.

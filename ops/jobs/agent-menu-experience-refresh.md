---
id: agent-menu-experience-refresh
enabled: true
owner: space:agent-menu
execution:
  kind: space_action
  slug: agent-menu
  action: refreshExperience
  args: {}
mode: task
schedule:
  kind: daily
  timezone: '@user.current'
  time: 07:37:46
metadata:
  tags: [cron:timing-window:3600s]
  originating_chat_context_json: '{"chat_id":"c5823657-d907-4bde-8700-069c1aed6e15","origin_provider":"main","chat_kind":"direct","provider":"main","event_kind":"message","require_mention":false,"device_id":"edc7b099462a70a0"}'
  presentation_locale: en-US
---
Invoke the web artifact's published scheduled action and retain its run history.

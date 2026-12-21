---
id: feed-pulse-05
enabled: true
mode: task
schedule:
  kind: daily
  timezone: "@user.current"
  time: "05:00:00"
---
# Muse Feed pulse 05:00

This system cron is executed directly by the daemon scheduler host (it admits the feed pulse run; no worker turn happens here). If a legacy worker reaches this prompt, stop after noting that there is no user-visible result.

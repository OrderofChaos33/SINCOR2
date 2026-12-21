---
id: defi-stage-watch-daily
title: DeFi stage watch — all 26 builds to product
enabled: true
owner: goal:sincor-speculative-defi-product-arm
mode: task
schedule:
  kind: daily
  timezone: '@user.current'
  time: 07:22:00
delivery:
  - chat_id: c5823657-d907-4bde-8700-069c1aed6e15
metadata:
  tags: [cron:flexible-time]
  originating_chat_context_json: '{"chat_id":"c5823657-d907-4bde-8700-069c1aed6e15","origin_provider":"main","chat_kind":"direct","event_kind":"message","require_mention":false,"device_id":"80b7c016e856cf40"}'
  presentation_locale: en-US
---
Run the DeFi stage watch check. Execute exactly this shell command via exec and wait for it to finish:

cd ~/workspace/sincor2 && PYTHONPATH=src:. ~/.venvs/sincor2/bin/python ~/workspace/goals/sincor-speculative-defi-product-arm/hidden_files/stage_watch.py

Then report back with the command's exit code and the COMPLETE stdout pasted verbatim. If the output begins with "WATCH:" it is a routine silent check — report it as such. If the output begins with "TOA LAUNCH RANKING" the watch has fired: include the entire brief verbatim as the report. On a nonzero exit, report the error text. Never modify the script, never touch production deploys or keys. Never write to ~/MEMORY.md or ~/memory/** by any means.

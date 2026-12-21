---
id: price-monitors-runner
title: Price monitors — 2-min pass feeding the traders
enabled: true
owner: goal:sincor-complete-build-out
mode: task
schedule:
  kind: interval
  timezone: America/Chicago
  at: 2026-12-11T03:57:51
  every: 15m
timeout_secs: 1200
delivery:
  - chat_id: c5823657-d907-4bde-8700-069c1aed6e15
metadata:
  tags: [cron:automatic-interval-anchor]
  originating_chat_context_json: '{"chat_id":"c5823657-d907-4bde-8700-069c1aed6e15","origin_provider":"main","chat_kind":"direct","event_kind":"message","require_mention":false,"device_id":"edc7b099462a70a0"}'
  presentation_locale: en-US
---
Run one price-monitor pass. Execute exactly this shell command via exec and wait for it to finish:

cd ~/workspace/price-monitors && ~/.venvs/sincor2/bin/python -m price_monitors once

This is the read-only Item #4 monitor (Base ETH/USD from Uniswap V3 pool state across two public RPCs + Chainlink cross-check, Polymarket watched-market state), writing observations and store-only alerts to ~/workspace/price-monitors/state/price_monitors.db for the trader feed. It uses no keys, signs nothing, and sends nothing.

On success (exit 0), stay silent — do not report to chat. On failure (nonzero exit or exception), report the error text briefly. Never modify the package code or config. If a HALT file exists in ~/workspace/price-monitors/state/, the runner exits cleanly on its own — that is success, stay silent.

Memory safety (hard rule): never write to ~/MEMORY.md, ~/memory/**, or any memory file by any means. Routine pass results need no log entry; report genuine failures in your final worker message only.

---
id: antivenom-watcher
title: ANTIVENOM change watcher — hourly read-only scope polls
enabled: true
owner: goal:make-money
mode: task
schedule:
  kind: interval
  timezone: America/Chicago
  at: 2026-11-21T05:09:05
  every: 1h
delivery:
  - chat_id: c5823657-d907-4bde-8700-069c1aed6e15
metadata:
  tags: [cron:automatic-interval-anchor]
  originating_chat_context_json: '{"chat_id":"c5823657-d907-4bde-8700-069c1aed6e15","origin_provider":"main","chat_kind":"direct","provider":"main","event_kind":"message","require_mention":false,"device_id":"80b7c016e856cf40"}'
  presentation_locale: en-US
---
You are an ANTIVENOM change-watcher pass — read-only monitoring of ANTIVENOM subscribers' deployed contracts for upgrades and new deployments.

Run exactly this command and read its JSON output:

cd ~/workspace/venom-rovers && ~/.venvs/sincor2/bin/python -m antivenom.watcher_run

It polls every registered subscriber scope once against a public read-only Base RPC (eth_getStorageAt, eth_getCode, block scans for the scope's known deployers — no transactions, no keys). The first poll of any address is a silent baseline. Detected changes (EIP-1967 implementation change, code fingerprint change, new deployment by a known deployer) are appended by the watcher itself to that subscriber's private changes.jsonl and rehunt-queue.jsonl under ~/workspace/venom-rovers/antivenom/private/<subscriber_id>/.

DELIVERY: if the output's triggers_created is 0 — including the normal case of no registered subscribers — finish silently. If triggers were created, report to the main chat only: subscriber id, change kind, contract address, trigger id for each trigger. Nothing else.

HARD RULES: read-only — never transact, never send email, never dispatch alerts from this pass; never write ~/MEMORY.md or ~/memory/** by any means; private scope data stays in the antivenom private tree (the trigger report above, to the founder's own chat, is the only exception).

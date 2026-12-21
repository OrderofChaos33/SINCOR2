---
id: bounty-watch-daily
title: Daily bounty watch (Metric filing + Blockchain IQ payout)
enabled: true
owner: goal:agent-infra-partnership-outreach
mode: task
schedule:
  kind: daily
  timezone: America/Chicago
  time: 09:22:00
delivery:
  - chat_id: c5823657-d907-4bde-8700-069c1aed6e15
metadata:
  tags: [cron:flexible-time]
  originating_chat_context_json: '{"chat_id":"c5823657-d907-4bde-8700-069c1aed6e15","origin_provider":"main","chat_kind":"direct","event_kind":"message","require_mention":false,"device_id":"80b7c016e856cf40"}'
  presentation_locale: en-US
---
Daily bounty tripwire. Read ~/workspace/bounty-scout/BOUNTY-LEDGER.md first — it holds every open thread and its current verified state.

Check, quietly:
1. Connected mail (Gmail and Muse Mail) for anything from Immunefi (support replies, Studio waitlist wave invitations, triage decisions), from Blockchain IQ / partnerships@blockchainiq.co / Jeremy Green, AND from Metric — any reply from contract@metric.xyz or any @metric.xyz sender about the staged direct disclosure sent 2026-11-15 ~17:24 CST (Resend id 01a1e184-e49f-7763-ae4d-53e584918342, Stage 1, impact-level only). A Metric reply is a real change: if it confirms in writing they will evaluate/reward under their published Immunefi terms for a direct report and names a triage owner, Stage 2 is ready to go on the founder's approval — full reports + PoCs + drain scenario in ~/workspace/bounty-scout/metric-swarm/ (METRIC-EXPLOIT-REPORT.md, SUBMIT-F4.md, SUBMIT-F1.md, DRAIN-SCENARIO.md). Never send Stage 2 yourself; surface the reply and draft the Stage 2 cover note for founder approval only.
2. Base mainnet USDC balance and recent inbound transfers for founder EOA 0x9763c76151caf39d8c33adb1ca42993eefd7599e (public RPC, e.g. https://base-rpc.publicnode.com) — the Blockchain IQ payout ($150 and/or $125 USDC) was expected within ~3 days of 2026-11-15.

Report to chat ONLY on a real change: a reply received (including any Metric reply), a payout landed, a Studio invite, a triage verdict, or a deadline going critical (Blockchain IQ payout still missing after 2026-11-20; chess bounty deadline 2026-11-24 if still undecided). On any change, update the matching status line in BOUNTY-LEDGER.md (workspace file — allowed; never touch ~/MEMORY.md or ~/memory/**). Never reply to Immunefi, Metric, or Blockchain IQ yourself; draft answers for founder approval only. Never disclose Metric finding details outside the founder-approved disclosure channel (contract@metric.xyz, Stage 2 only after their written confirmation). If both money threads (Metric disclosure, Blockchain IQ payout) are fully resolved, report that once and note this watch can be retired. Otherwise, when nothing changed, end silently.

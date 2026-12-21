---
id: base-bounty-scan-24-7
title: Base bounty & audit-market scan — 24/7 lead finding + outreach queue
enabled: true
owner: goal:agent-infra-partnership-outreach
mode: task
schedule:
  kind: interval
  timezone: America/Chicago
  at: 2026-11-13T14:07:32
  every: 1h
timeout_secs: 3600
delivery:
  - chat_id: c5823657-d907-4bde-8700-069c1aed6e15
metadata:
  tags: [cron:automatic-interval-anchor]
  originating_chat_context_json: '{"chat_id":"c5823657-d907-4bde-8700-069c1aed6e15","origin_provider":"main","chat_kind":"direct","event_kind":"message","require_mention":false,"device_id":"80b7c016e856cf40"}'
  presentation_locale: en-US
---
Run one persistent lead-finding pass for SINCOR's Pillar 2 indie offer: a rapid 48-hour AI-assisted Foundry fuzzing & security check for indie Base launches at $500–$1,500 in USDC (this is the indie tier; the $9,500 / 5-day audit is a separate lane — do not mix them). Founder directive 2026-11-12: this pipeline runs 24/7 — find leads continuously, keep the outreach queue stocked.

SOURCES (scan all four every pass):
1. Immunefi — live bug-bounty programs on Base / Base-native protocols, smaller/indie programs first. Record project, chain confirmation, max bounty, in-scope contracts, program URL.
2. Code4rena — live/upcoming audit contests on Base or Base-native protocols. Record project, dates, prize pool, URL.
3. Sherlock — same: live/upcoming contests on Base, prize pools, dates, URL.
4. GitHub issue bounties on Base — paid bounty issues (bounty/x402 labels, Base ecosystem repos) a Foundry/Solidity security skill set could claim. Work from ~/workspace/bounty-scout/ state (read its RESULTS.md files first; do not re-scan cells already covered — extend coverage to unscanned cells instead).

DEDUPE (persistence): keep state at ~/workspace/goals/agent-infra-partnership-outreach/hidden_files/base-bounty-scan-state.json (seen program/contest/issue URLs + targets already queued). Each pass reports and queues ONLY genuinely new entries. Update the state file every pass. Maintain the cumulative ranked target list at ~/workspace/goals/agent-infra-partnership-outreach/files/base-bounty-targets.md (write it inside the goal workspace; never into ~/workspace/your_files/).

OUTREACH QUEUE: for each NEW indie Base launch target with a PUBLIC contact route (from the project's own site/X/Discord — NEVER guess an email; commit-metadata emails only when sourced by the lead resolver at ~/workspace/lead-autopilot/), draft a per-target pitch from this approved shape and stage it as its own file under ~/workspace/goals/agent-infra-partnership-outreach/hidden_files/outreach-queue/: short, honest — AI-assisted Foundry fuzzing + invariant checks, human-reviewed, 48-hour turnaround, $500–$1,500 USDC, explicitly NOT a formal audit, never use the word "certified". Drafts are STAGED ONLY — sends execute exclusively through the founder's existing one-tap approval paths (Command Center / direct founder order). Never send anything from this job.

RULES: clean-room only (public pages, official docs). HARD SERVICE LIMIT: after any 403 rate-limit response from GitHub, STOP all GitHub requests for that scope in this pass — no retries, no workarounds; note the partial state in the state file and continue with the other sources. Zeros reported as zeros. Every claim carries its source URL. NEVER write to ~/MEMORY.md or ~/memory/** by any means.

DELIVERY: report to chat ONLY when a pass finds NEW targets (state the count, the names, and how many drafts were queued). On a no-change pass, end silently. When in doubt on a non-gated judgment call, use TOA per the standing directive (threshold 0.55, never lowered); hard gates (sends, funds, merges, deploys, keys, legal) are never TOA questions.

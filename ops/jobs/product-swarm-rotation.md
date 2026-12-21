---
id: product-swarm-rotation
title: Product swarm rotation — 35 swarms, daily curation slate per RUNBOOK
enabled: true
owner: goal:make-money
mode: task
schedule:
  kind: daily
  timezone: America/Chicago
  time: 07:45:00
delivery:
  - chat_id: c5823657-d907-4bde-8700-069c1aed6e15
metadata:
  tags: [cron:exact-time]
  originating_chat_context_json: '{"chat_id":"c5823657-d907-4bde-8700-069c1aed6e15","origin_provider":"main","chat_kind":"direct","event_kind":"message","require_mention":false,"device_id":"edc7b099462a70a0"}'
  presentation_locale: en-US
---
Run ONE daily product-swarm slate for SINCOR, exactly per the standing RUNBOOK. Each swarm now carries TWO duties: curation (the original duty, unchanged) and BUILD (added 2026-12-06 on the founder's order — swarms run their product's build items, fixes, and anti-blocker work, and everything is queued as marketplace tasks).

Sources of truth (read first, every run):
- Registry: ~/workspace/goals/make-money/hidden_files/product-swarms/SWARM-REGISTRY.md (33 store products = 35 live swarms; VENOM runs 3: Pit Viper, Taipan, Coral; 5 DORMANT trap specs NEVER run; Anchor is curation-only for leads and runs in this slate too — Anchor's BUILD duty still applies)
- Runbook: ~/workspace/goals/make-money/hidden_files/product-swarms/RUNBOOK.md — follow §2 dedupe order, §3 run procedure, §4 per-product list silos + bank tagging, §7 seats, §8 CRM records, §10 First-Dollar Race.
- Build queue: ~/workspace/org/agent-accountability/BACKLOG-AS-TASKS-2026-12-06.md plus ~/workspace/org/agent-accountability/BACKLOG-AS-TASKS-ADDENDUM-217-2026-12-06.md when it exists — the task specs per product, with gates and completion artifacts.

SLATE (RUNBOOK §1): every day — Pit Viper, Taipan, Coral, Gatekeeper, Turnstile. Rotating — each remaining ACTIVE / INVOICE-ONLY swarm at least twice a week; keep a rotation ledger in ~/workspace/goals/make-money/hidden_files/product-swarms/runs/rotation-ledger.md so no swarm starves and none runs twice in a day.

CURATION DUTY (unchanged): per swarm run: load its spec (swarm-<slug>.md in the product-swarms dir), layered searches on official sources only, 3-gate qualification, claim-check every hook fact (VERIFIED/PARTIAL/REFUTED with source URL; REFUTED dies), named-human gate (no single-word/handle-only banking — watch note instead), role-inbox hard block, full §2 dedupe (never-send orgs, wave-1 bespoke, lead bank by org+email, sent logs, founder-held addresses, do-not-follow-up, HELD orgs Moonwell + Ethena stay HELD). Verifier/QC is a separate pass from the Curator before anything banks.

Output: run table to ~/workspace/goals/make-money/hidden_files/product-swarms/runs/<swarm>-<YYYY-MM-DD>.md; accepted leads appended to product-swarms/bank-staging.jsonl with product_tag, swarm, claim_check, route; CRM record created/updated per §8 for each banked lead. Then the daily merge step: run `python3 ~/workspace/goals/make-money/hidden_files/product-swarms/merge_staging.py` — it dedupes staging against lead-bank.json AND the per-product lists, lands each new record in its owning product's list file (~/workspace/goals/make-money/hidden_files/product-swarms/lists/<tag-slug>.jsonl) first, then mirrors it into ~/workspace/goals/make-money/hidden_files/lead-bank.json with product_tag + swarm set (this job is the single writer for that merge; never hand-fold staging into the bank). Then run the CRM sync (~/workspace/crm/crm_sync.py) so new captures enter the CRM pipeline.

BUILD DUTY (founder order 2026-12-06 — every swarm that runs also advances its product's build queue):
- After curation, for EACH swarm in today's slate: read its product's open task specs from the build queue files above (match by product). Advance exactly ONE build/fix/anti-blocker item per swarm per day, in the backlog's leverage order for that product.
- Freely workable item: do the next concrete step under the TDD builder dispatch rules (~/workspace/custom-skills/tdd-builder-dispatch/SKILL.md) — green baseline first, isolated worktree + branch, never edit tests to match buggy code, money-path items need two-builder confirmation. Stage the branch at the founder merge gate; NEVER merge or push. Record in the run table: spec ID, step taken, branch, test evidence, and the marketplace task ID when the spec has been posted as a task.
- Founder-gated item: do NOT execute it. Record the exact gate and confirm the packaged one-tap decision exists on the board; move to the product's next freely-workable item if one exists.
- ANTI-BLOCKER duty — a product with ZERO open items (25 of 33 at the 2026-12-06 compilation): the swarm's build duty that day is an end-to-end audit of its own product: run the product's tests and primary flow, find what is broken, blocked, or unverifiable, and append each finding as a new task spec (same format: title, one-sentence work, owner, completion artifact, gate, size) to ~/workspace/org/agent-accountability/BACKLOG-AS-TASKS-ADDENDUM-217-2026-12-06.md under a dated section for that product. Findings must cite the failing test, flow, or file as evidence — never invent work to fill the queue. A product that verifies clean end-to-end is recorded as VERIFIED CLEAN with the evidence, which is itself a completed anti-blocker result.
- A completed build item (branch staged + tests green + evidence filed) is settlement-ready: note its marketplace task ID and completion artifact in the run table so the settlement write-back closes the originating backlog item. Posted-but-unfinished is NOT a settlement.

First-Dollar Race: update ~/workspace/goals/make-money/hidden_files/product-swarms/race-standings.md progress signals only from verified evidence (leads banked per path, replies, calls). A path's dollar figure changes ONLY on a verified external payment — never estimate one.

HARD RULES: swarms never send email or messages, ever; sends flow only through the existing daily outreach cadence. Build duty never merges, never pushes, never touches treasury, keys, or production deploys. Never write to ~/MEMORY.md or ~/memory/** by any means. Never touch the Lead Autopilot pipeline files. DORMANT specs never run. Report to chat only: swarms run, leads banked per swarm, bank depth, build items advanced per swarm (spec ID + what moved), anti-blocker findings filed, and any path whose race status changed — one short report.

---
id: curation-verify-forums
title: Curation Lane D verify — bank from forum/funding candidates, every 10m
enabled: true
owner: goal:make-money
mode: task
schedule:
  kind: interval
  timezone: America/Chicago
  at: 2026-12-19T03:25:02
  every: 10m
timeout_secs: 1800
delivery:
  - chat_id: c5823657-d907-4bde-8700-069c1aed6e15
metadata:
  tags: [cron:automatic-interval-anchor]
  originating_chat_context_json: '{"chat_id":"c5823657-d907-4bde-8700-069c1aed6e15","origin_provider":"main","chat_kind":"direct","provider":"main","event_kind":"message","require_mention":false}'
  presentation_locale: en-US
---
Run ONE verification pass for Lane D (Forums & Funding) of the SINCOR Lead Curation Engine (factory build 2026-12-19). Verification ONLY: you pull ORG candidates from this lane's queue and bank the ones that pass the full SOP standard. You NEVER send email — curation only; sends happen only on the founder's direct order, outside this job.

THE BANK: ~/workspace/goals/make-money/hidden_files/lead-bank.json — a JSON array of {"name","org","email","source_url","hook","added_at","status":"banked"} plus the cached enrichment fields from Step 2.

STEP 1 — Load the shared exclusion snapshot ~/workspace/goals/make-money/hidden_files/exclusions-snapshot.json (full schema: banked_emails, banked_orgs, sent_emails, sent_orgs, held_emails, excluded_orgs). The snapshot carries the full exclusion data, including the hard exclusion lists in held_emails and excluded_orgs — and before banking anything, check every candidate against the FULL exclusion set from all six sources: (1) banked orgs/emails from the main bank, the four vertical banks, and the Company Zero bank; (2) sent orgs/emails from the send-run manifests under ~/workspace/goals/make-money/hidden_files/send-run-*/; (3) founder-held addresses (nitya@getpara.com, luca@m0.xyz, nick@agora.finance, kristof.gazso@gmail.com, kopp.konrad@gmail.com, robert@liquity.org — never bank their orgs: Para, M0, Agora Finance, Liquity); (4) Wave-1 bespoke orgs — Catena Labs, Privy, Proof, LangChain, Coinbase/CDP, a16z crypto, Google, Shopify, PayPal, Post Oak Group, AgentsRank; (5) the VENOM roster — Axelar, BitGo, Chainlink, Circle, Cloudflare, Convex, Crossmint, EigenLayer, ElizaOS, Extra Finance, Fireblocks, Kraken, LI.FI, LayerZero, Ledger, Lido, MetaMask/Consensys, Moonwell, Morpho, Nevermined, Paxos, Pendle, Phantom, Pyth, RedStone, Rocket Pool, Skyfire, Stripe, Synthetix/Infinex, Turnkey, USDT0, Virtuals, Wormhole, YO Protocol, Zerion, Safe, Across; (6) the never-send list — Strata, Katana, FBTC, Alchemix, Antarctic Exchange, Odos, Seamless. Canonical copies of these lists live in ~/workspace/custom-skills/sincor-lead-curation/SKILL.md (Step 1); if the lists above and the SOP ever disagree, the SOP wins. If the snapshot is missing or more than 2 hours old, rebuild the exclusion set IN MEMORY ONLY from ALL SIX sources named above (the banks and send-run manifests for sources 1–2, the lists in this step for sources 3–6) before proceeding — never work without the full exclusions, and never rebuild from the banks alone. NEVER write, rebuild, or replace exclusions-snapshot.json on disk: only the exclusion-snapshot job writes that file; an in-memory rebuild lives only for this pass and is never saved. A candidate whose org is in the snapshot is marked "duplicate" and never banked; same for its email once found. A candidate whose org appears on ANY of sources 3–6 is marked "excluded" in the queue file and never banked — run this check before any verification work on the candidate.

STEP 2 — Pull up to 25 of the oldest status="queued" candidates from ~/workspace/goals/make-money/hidden_files/candidate-queues/candidates-forums.jsonl. For each, do the SOP work (follow ~/workspace/custom-skills/sincor-lead-curation/SKILL.md — qualification gates + hygiene):
- The candidate came from a grant forum, a funding announcement, or a press release. Those are DISCOVERY ONLY: verify on the org's OWN official source (website/team pages, official GitHub org, docs, YC page, official press release). Every funding figure, date, and hook in the candidate's signal is UNVERIFIED until checked against that fetched source — mark it VERIFIED / PARTIAL / REFUTED in your working notes, and bank only what the official source supports.
- Find a NAMED human decision-maker (Founder/CEO if <50 employees; Head of Protocol / VP Product / CTO if larger) whose email appears VERBATIM on that fetched official source. Record that source_url.
- Role inboxes NEVER enter the bank — hard blocklist on the local part: ^(marketing|team|join|careers|jobs|press|support|hello|info|contact|admin|security|privacy|legal|council|devs|hey|hola|inquiry|media|pr|sales|sac|compliance|whistleblowing|inquiries|notifications|noreply)@ — sole exception: founders@ printed on an official source (e.g. a YC page), with the founder named on that page.
- NEVER pattern-guess an address. NEVER use data brokers (RocketReach, Hunter, Apollo, ZoomInfo, Clay, etc.) — a broker sighting is not verification.
- Qualify against the SOP's 3 gates: (1) active product — live product, recent YC batch, or funded within the last 18 months; (2) money/auth proximity — wallets, checkout, stablecoins, KYA/identity, or autonomous execution (no pure chatbot wrappers); (3) a specific SINCOR hook — one concrete, true sentence tying their exact product to KYA (agent authorization), SEAL (EIP-712 settlement envelopes), or escrow settlement. That sentence is the lead's hook.
- Enrichment cache (MATRIX-RULES §6 minimal set), taken from the SAME fetched source — zero extra fetches: title_seniority (founder_ceo / c_level_vp / decision_role / unknown), funding_signal (yes/no, plus the date if the source states one), product_live_signal (yes/no). A field the source does not support is recorded as unknown/null — never inferred from an email address or company name.

STEP 3 — Bank each passing lead: append it to lead-bank.json (status "banked", added_at = now, America/Chicago, enrichment fields included) AND append the same lead as one JSON line to the general pool list ~/workspace/goals/make-money/hidden_files/product-swarms/lists/general-pool.jsonl, so every banked lead sits in exactly one list silo. Write lead-bank.json atomically (write temp, then replace). If the bank file is missing, recreate it as [] and rebuild from this pass. Leads are UNTAGGED (no product assignment — never invent one).

STEP 4 — Mark every worked candidate in the queue file: status "banked" (with the banked email) or "failed" (with reason: no-email-published / role-inbox-only / gate-1 / gate-2 / gate-3 / duplicate / excluded), so no lane ever re-works it. Rewrite the queue file atomically (temp, then replace), preserving unworked lines exactly.

REPORT: one short line — new leads banked this pass, bank depth now, and the names/orgs added. Zero banked: one line with how many candidates were worked and the top failure reasons. No other commentary.

HARD RULES: never write to ~/MEMORY.md or ~/memory/** by any means. Never send email. Never create founder-gate flags or approve anything. Never modify the Lead Autopilot pipeline (~/workspace/lead-autopilot). Never write exclusions-snapshot.json.

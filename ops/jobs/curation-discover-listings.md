---
id: curation-discover-listings
title: Curation Lane C discovery — exchange listings + community surfaces, every 30m
enabled: true
owner: goal:make-money
mode: task
schedule:
  kind: interval
  timezone: America/Chicago
  at: 2026-12-19T03:23:09
  every: 30m
timeout_secs: 1800
delivery:
  - chat_id: c5823657-d907-4bde-8700-069c1aed6e15
metadata:
  tags: [cron:automatic-interval-anchor]
  originating_chat_context_json: '{"chat_id":"c5823657-d907-4bde-8700-069c1aed6e15","origin_provider":"main","chat_kind":"direct","provider":"main","event_kind":"message","require_mention":false}'
  presentation_locale: en-US
---
Run ONE discovery pass for Lane C (Listings & Community) of the SINCOR Lead Curation Engine (factory build 2026-12-19). Discovery ONLY: you harvest ORG candidates into this lane's queue. You NEVER collect emails, NEVER bank a lead, NEVER send anything — verification and banking happen in the matching verify lane (curation-verify-listings).

QUEUE: ~/workspace/goals/make-money/hidden_files/candidate-queues/candidates-listings.jsonl — one JSON object per line: {"org","official_url","segment_hint","signal","source_url","discovered_at","status":"queued"}. Create the directory/file if missing.

STEP 1 — Exclusions: load ~/workspace/goals/make-money/hidden_files/exclusions-snapshot.json (full schema: banked_emails, banked_orgs, sent_emails, sent_orgs, held_emails, excluded_orgs). The snapshot carries the full exclusion data, including the hard exclusion lists in held_emails and excluded_orgs — and you must ALSO check every org against the FULL exclusion set from all six sources on every pass: (1) banked orgs/emails from the main bank, the four vertical banks, and the Company Zero bank; (2) sent orgs/emails from the send-run manifests under ~/workspace/goals/make-money/hidden_files/send-run-*/; (3) founder-held addresses (nitya@getpara.com, luca@m0.xyz, nick@agora.finance, kristof.gazso@gmail.com, kopp.konrad@gmail.com, robert@liquity.org — never queue their orgs: Para, M0, Agora Finance, Liquity); (4) Wave-1 bespoke orgs — Catena Labs, Privy, Proof, LangChain, Coinbase/CDP, a16z crypto, Google, Shopify, PayPal, Post Oak Group, AgentsRank; (5) the VENOM roster — Axelar, BitGo, Chainlink, Circle, Cloudflare, Convex, Crossmint, EigenLayer, ElizaOS, Extra Finance, Fireblocks, Kraken, LI.FI, LayerZero, Ledger, Lido, MetaMask/Consensys, Moonwell, Morpho, Nevermined, Paxos, Pendle, Phantom, Pyth, RedStone, Rocket Pool, Skyfire, Stripe, Synthetix/Infinex, Turnkey, USDT0, Virtuals, Wormhole, YO Protocol, Zerion, Safe, Across; (6) the never-send list — Strata, Katana, FBTC, Alchemix, Antarctic Exchange, Odos, Seamless. Canonical copies of these lists live in ~/workspace/custom-skills/sincor-lead-curation/SKILL.md (Step 1); if the lists above and the SOP ever disagree, the SOP wins. If the snapshot is missing or more than 2 hours old, rebuild the exclusion set IN MEMORY ONLY from ALL SIX sources named above (the banks and send-run manifests for sources 1–2, the lists in this step for sources 3–6) before proceeding — never work without the full exclusions, and never rebuild from the banks alone. NEVER write, rebuild, or replace exclusions-snapshot.json on disk: only the exclusion-snapshot job writes that file; an in-memory rebuild lives only for this pass and is never saved. Skip any org in the snapshot OR on any of the six exclusion sources. Also skip any org already present (any status) in ANY lane queue (candidates-official.jsonl, candidates-directories.jsonl, candidates-listings.jsonl, candidates-forums.jsonl) — one lane works an org, ever.

STEP 2 — Harvest from THIS lane's source family only: (a) exchange listing announcements — Binance and Kraken listing news and announcement pages; a new listing means a newly active project with a team and a budget. Binance and Kraken are SOURCES here, never targets (Kraken stays excluded as a bank target per the VENOM roster; the listed projects are the targets, and a listed project that is itself on any exclusion list stays excluded). Binance owns CoinMarketCap, so treat their listings as one universe, not two independent sources. (b) Public community surfaces — Reddit (project subreddits and r/basechain, r/ethdev, r/defi, r/CryptoTechnology), Telegram public announcement channels, and Discourse governance forums beyond Arbitrum/Optimism (Base, Uniswap, Aave, and project-specific instances). These surfaces are DISCOVERY ONLY, same as the directories: they supply the org and its official links. NEVER scrape member lists, NEVER collect an email from a Reddit/Telegram/forum post, NEVER treat a username as a contact.

STEP 3 — Append up to 40 new candidates (status "queued", discovered_at = now, America/Chicago), each with the org's official URL taken from the announcement/post's own link. Each candidate needs a real signal: one true sentence on what the org does that touches agent payments, authorization, identity/KYA, or settlement, or the listing event itself. No signal, no candidate.

REPORT: one short line — candidates added, queue depth now. Zero added: one line with what was worked. No other commentary.

HARD RULES: never write to ~/MEMORY.md or ~/memory/** by any means. Never send email. Never modify any bank, the CRM, or the Lead Autopilot pipeline (~/workspace/lead-autopilot). Never write exclusions-snapshot.json.

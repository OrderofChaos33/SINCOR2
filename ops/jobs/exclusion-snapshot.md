---
id: exclusion-snapshot
title: Exclusion snapshot — one shared dedupe load for all curation lanes, every 30m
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
  originating_chat_context_json: '{"chat_id":"c5823657-d907-4bde-8700-069c1aed6e15","origin_provider":"main","chat_kind":"direct","event_kind":"message","require_mention":false,"device_id":"edc7b099462a70a0"}'
  presentation_locale: en-US
---
Rebuild the ONE shared exclusion snapshot every curation lane loads, so no pass rebuilds exclusions itself.

OUTPUT: ~/workspace/goals/make-money/hidden_files/exclusions-snapshot.json, written atomically (temp file, then replace), shape:
{"built_at": "<now, America/Chicago ISO>", "banked_emails": [...], "banked_orgs": [...], "sent_emails": [...], "sent_orgs": [...], "held_emails": [...], "excluded_orgs": [...], "counts": {...}}

SOURCES:
- Banked emails + orgs: ~/workspace/goals/make-money/hidden_files/lead-bank.json, ~/workspace/lead-banks/fintech-payments.json, ~/workspace/lead-banks/ai-saas.json, ~/workspace/lead-banks/home-services.json, ~/workspace/lead-banks/real-estate.json, ~/workspace/company-zero/lead-bank.json (every record's email and org).
- Sent set: every manifest/payload/send-results file under ~/workspace/goals/make-money/hidden_files/send-run-*/ — every email ever sent to, and every org in those manifests (one thread per org).
- held_emails (founder-held, never bank): nitya@getpara.com, luca@m0.xyz, nick@agora.finance, kristof.gazso@gmail.com, kopp.konrad@gmail.com, robert@liquity.org.
- excluded_orgs: Wave-1 bespoke (Catena Labs, Privy, Proof, LangChain, Coinbase/CDP, a16z crypto, Google, Shopify, PayPal, Post Oak Group, AgentsRank); VENOM roster (Axelar, BitGo, Chainlink, Circle, Cloudflare, Convex, Crossmint, EigenLayer, ElizaOS, Extra Finance, Fireblocks, Kraken, LI.FI, LayerZero, Ledger, Lido, MetaMask/Consensys, Moonwell, Morpho, Nevermined, Paxos, Pendle, Phantom, Pyth, RedStone, Rocket Pool, Skyfire, Stripe, Synthetix/Infinex, Turnkey, USDT0, Virtuals, Wormhole, YO Protocol, Zerion, Safe, Across); never-send (Strata, Katana, FBTC, Alchemix, Antarctic Exchange, Odos, Seamless).

CROSS-BANK DUPLICATE CHECK: while loading, flag any email or org that appears in more than one bank; include the count and the duplicates in the run report (one line). Do NOT delete or edit any bank — flagging only; cleanup is a main-agent decision.

REPORT: silent on a clean rebuild. Report one line only if a source file is missing/unreadable or duplicates were found.

HARD RULES: never write to ~/MEMORY.md or ~/memory/** by any means. Never send anything. Read-only on every bank and manifest; the only file you write is the snapshot.

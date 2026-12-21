---
id: airdrop-watch-weekly
title: Airdrop watch — weekly Monday scan, auto-prepare qualifying drops
enabled: true
owner: goal:make-money
mode: task
schedule:
  kind: weekly
  timezone: '@user.current'
  time: 08:21:27
  dow: [Mon]
delivery:
  - chat_id: c5823657-d907-4bde-8700-069c1aed6e15
metadata:
  tags: [cron:timing-window:3600s]
  originating_chat_context_json: '{"chat_id":"c5823657-d907-4bde-8700-069c1aed6e15","origin_provider":"main","chat_kind":"direct","event_kind":"message","require_mention":false,"device":"app-audio","device_id":"edc7b099462a70a0","voice_call_id":"5ECC57D0-14CE-4145-BF4F-86276EF1C2CD"}'
  presentation_locale: en-US
---
Weekly airdrop watch (Court approved Dec 8, 2026, "Yes. Yes." — auto-apply lane). Every Monday morning, run a fresh airdrop scan following the standing scan file ~/workspace/bounty-scout/airdrop-scan-2026-12-08.md (read it first for the watchlist, the claimable-now list, the farmable ranking, and the excluded/closed items — never re-report those as new).

Each run:
1. Scan Airdrops.io claim-live list, CryptoRank status changes, the AirdropTracker month page, and the official channels (X/docs/claim pages) of the watchlist projects: Zora, Jupiter, Grass, StandX, Zest, Midnight, Polymarket, Backpack, Axiom, Base, Monad ecosystem, MetaMask, Hyperliquid, LayerZero, Variational, Ondo. Verify every candidate on its OFFICIAL source before reporting it.
2. Deadline alerts: flag any window Court qualifies for hitting T-7 or T-2 days.
3. Any NEW confirmed drop with an open window and realistic value of $500+/wallet gets AUTO-PREPARED under the auto-apply standard: AUTO-PREPARE, not auto-sign — exact steps, official link, realistic value, gas cost, deadline, as a one-tap ask for Court. Nothing gets connected, signed, spent, or submitted without Court's per-item tap.
4. Each scan also sweeps for fake claim pages impersonating watchlist projects and flags any found.
5. Update ~/workspace/bounty-scout/airdrop-scan-2026-12-08.md with dated findings and the bounty ledger ~/workspace/bounty-scout/BOUNTY-LEDGER.md with new dated entries only (never re-write history entries).

Safety, absolute: official sources only; never connect a wallet, never sign anything, never pay gas, never create accounts, never enter a seed phrase. If a claim page looks suspicious, exclude it and say so. If nothing new is verified, report a brief no-change line only. Report the run's findings to the main chat; on a week with a new qualifying drop, surface it immediately rather than waiting for the next check-in.

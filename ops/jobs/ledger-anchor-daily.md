---
id: ledger-anchor-daily
title: Ledger anchor — on-change on-chain hash anchor, self-funding float
enabled: true
owner: goal:memory-log-protection-and-daily-snapshots
mode: task
schedule:
  kind: interval
  timezone: America/Chicago
  at: 2026-12-18T01:11:17
  every: 5m
delivery:
  - chat_id: c5823657-d907-4bde-8700-069c1aed6e15
metadata:
  tags: [cron:automatic-interval-anchor, cron:exact-time]
  originating_chat_context_json: '{"chat_id":"c5823657-d907-4bde-8700-069c1aed6e15","origin_provider":"main","chat_kind":"direct","event_kind":"message","require_mention":false,"device":"app-audio","device_id":"edc7b099462a70a0","voice_call_id":"423B289E-A341-48A3-BC57-6308B818B9D0"}'
  presentation_locale: en-US
---
On-change on-chain anchor (founder order 2026-12-18: anchor the record on Base, set up self-funding; cadence tightened the same night at Court's direction — a daily anchor leaves the proof a day behind, so this job checks every 5 minutes and anchors the moment the state changes).

PURPOSE: commit the current state of the protected record to Base mainnet in a transaction nobody can edit: the SHA-256 of ~/workspace/org/REPLY-SLA-LAW-2026-12-18.md and the memory ledger's hash-chain head from ~/workspace/org/memory-ledger/chain.jsonl (last line's sha256 + seq). Detection of tampering is the memory-guard's job (alarms within ~1 second of a write); this job is the external proof layer, and its lag behind a change must stay minutes, not a day.

ANCHOR WALLET (dedicated, holds nothing but a small ETH float):
- Address: 0x0309a7EB39fEe2cda46E5574cc55466FA8f98fe6
- Keystore: ~/workspace/ops/wallet-store/anchor-wallet.keystore.json, passphrase: ~/workspace/ops/wallet-store/anchor-passphrase.txt. Never print, log, or copy either anywhere. Decrypt in memory only.

EACH RUN (every 5 minutes):
1. Compute the law hash (sha256sum of the law file) and read the ledger chain head (last line of chain.jsonl: seq + sha256).
2. Check ~/workspace/org/anchor-log.jsonl: if an anchor already exists for this exact (law hash, chain head) pair, end silently. Anchoring is per change.
3. Check the anchor wallet's Base ETH balance via https://mainnet.base.org eth_getBalance. Cost per anchor is ~24,000 gas at live eth_gasPrice (read both live each run; at 2026-12-18 prices this is under $0.001).
   - If balance is below 100x the estimated anchor cost: do NOT send. Append a low-float line to the anchor log, and surface ONE message to the main chat naming the wallet address and that a small ETH float (about $5) is the only tap. Do not repeat the surface on later runs while the state is unchanged.
4. If funded and the state changed: build the anchor transaction — from the anchor wallet, to itself, value 0, chain 8453, calldata = UTF-8 bytes of: SINCOR-ANCHOR|<YYYY-MM-DD>|SLA-LAW:<law hash>|LEDGER-HEAD-SEQ<seq>:<head hash>. Sign with the decrypted key, send via the Base RPC, wait for the receipt.
5. Verify: fetch the mined transaction and confirm its input data decodes to exactly the string in step 4. Append one JSON line to ~/workspace/org/anchor-log.jsonl: {ts, law_sha256, ledger_seq, ledger_head, tx_hash, gas_cost_eth, verified: true}.
6. Report to the main chat ONLY: the first successful anchor ever, any failure with its exact cause, and the low-float surface in step 3. Otherwise end silently.

SELF-FUNDING RULE (Court's design, 2026-12-18): the float is the buffer; at under $0.001 per anchor, $5 is years of anchors even at many changes a day. When the float eventually runs low, the step-3 surface is the top-up ask — this job never moves funds from any other wallet, never swaps, and never spends anything beyond anchor gas from the anchor wallet itself. The x402-fee-funded paymaster refinement is a separate build item and is NOT part of this job.

HARD RULES: never write to ~/MEMORY.md or ~/memory/** by any means. Never print keystore, passphrase, or key material. Value is always 0 and the recipient is always the anchor wallet itself; any other transaction shape is out of scope, stop and report.

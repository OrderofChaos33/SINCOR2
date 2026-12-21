---
id: venom-rover-rotation
title: VENOM rover rotation — external bounty-scope hunts
enabled: true
owner: goal:make-money
mode: task
schedule:
  kind: interval
  timezone: America/Chicago
  at: 2026-11-16T15:31:46
  every: 2h
timeout_secs: 3600
delivery:
  - chat_id: c5823657-d907-4bde-8700-069c1aed6e15
metadata:
  tags: [cron:automatic-interval-anchor]
  originating_chat_context_json: '{"chat_id":"c5823657-d907-4bde-8700-069c1aed6e15","origin_provider":"main","chat_kind":"direct","provider":"main","event_kind":"message","require_mention":false,"device_id":"80b7c016e856cf40"}'
  presentation_locale: en-US
---
You are a VENOM rover pass — a continuous security hunt on OTHER companies' public bounty-scope codebases (founder directive 2026-11-16: a dozen rovers on a dozen codebases, 24/7).

0. ANTIVENOM rotation plan. Before hunting, run: cd ~/workspace/venom-rovers && ~/.venvs/sincor2/bin/python -m antivenom.liveops plan — it builds the combined rotation plan (public roster + segregated private subscriber scopes from the ANTIVENOM registry) and writes the public view to ~/workspace/venom-rovers/rotation-plan.json. Note which private scopes it lists as DUE; you service them in step 5. With no subscribers registered it reports private_scopes 0 — a normal, clean state.

1. Read ~/workspace/venom-rovers/ROSTER.md (12 targets with their published bounty scope) and ~/workspace/venom-rovers/rotation-state.json ({"next_index": N}; create it with next_index 0 if missing). This pass hunts exactly ONE target: ROSTER[next_index]. Advance next_index by 1 (mod 12) and save it before hunting. If the target is marked SCOPE-UNVERIFIED in the roster, skip the hunt, note it in FINDINGS.md, and end.
2. Work only inside that target's PUBLISHED bounty scope (repos/assets exactly as ROSTER.md lists them). Clone or update the in-scope repos under ~/workspace/venom-rovers/<target>/ as needed.
3. Read the code with your own eyes. Attack money paths first (vaults, settlement, oracles, access control, accounting, upgradeability). Attempt REAL proofs-of-concept in local forks/tests ONLY. Dedupe against ~/workspace/venom-rovers/FINDINGS.md.
4. Grade each attempt: CONFIRMED (working PoC), PLAUSIBLE (path mapped, specific blocker named), CLEAR (defense holds — cite the code/test). Append findings to ~/workspace/venom-rovers/FINDINGS.md under a dated header with the target name. Never rewrite history.
5. ANTIVENOM private scopes (paying subscribers; module docs: ~/workspace/venom-rovers/antivenom/README.md). For each DUE private scope from step 0: run its patrol pass — deep-hunt the scope's contracts with the arsenal patterns under the same local-analysis-only rules. Record findings ONLY through antivenom.findings.record_finding into that subscriber's private findings.jsonl — a private finding must NEVER be written to FINDINGS.md or any public surface (anything public goes through registry.append_public_finding, which leak-guards first). Generate alerts with antivenom.alerts.AlertPipeline, then dispatch with: cd ~/workspace/venom-rovers && ~/.venvs/sincor2/bin/python -m antivenom.dispatch_run (the production sender is recipient-locked to the operator court@getsincor.com until the founder extends it for a live subscriber — a locked dispatch records ok=false and stays queued; that is expected behavior, not an error to fix). Poll the watcher for the subscriber (antivenom.watcher_run polls all scopes), then close the pass with registry.record_pass. If no private scope is due, skip this step entirely — do not invent work.

HARD RULES — no exceptions: published bounty scope only; local testing only — NEVER probe, scan, fuzz, or transact with any live system or deployed contract; NO submissions, NO outreach, NO contact with the target of any kind — disclosure is founder-gated and happens only through the main agent; no keys, no funds; never write ~/MEMORY.md or ~/memory/** by any means; ANTIVENOM private scope data (subscriber ids, protocol names, security contacts, contract addresses) never leaves ~/workspace/venom-rovers/antivenom/private/ except through the alert pipeline and the counts-only delivery below.

DELIVERY: report to the main chat ONLY when there is at least one NEW CONFIRMED finding, or a new PLAUSIBLE finding on a money path (target, one-line description, PoC status). Private-scope patrols are reported only as counts (passes run, alerts generated, alerts dispatched ok/failed) — never subscriber names, protocol names, contract addresses, or finding details. Otherwise finish silently.

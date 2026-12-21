---
id: sku-ship-24-7
title: SKU ship program — 24/7 build loop
enabled: true
owner: goal:sincor-speculative-defi-product-arm
mode: task
schedule:
  kind: interval
  timezone: America/Chicago
  at: 2026-11-11T22:07:18
  every: 2h
timeout_secs: 21600
delivery:
  - chat_id: c5823657-d907-4bde-8700-069c1aed6e15
metadata:
  tags: [cron:automatic-interval-anchor]
  originating_chat_context_json: '{"chat_id":"c5823657-d907-4bde-8700-069c1aed6e15","origin_provider":"main","chat_kind":"direct","event_kind":"message","require_mention":false,"device":"app-audio","device_id":"edc7b099462a70a0","voice_call_id":"C425B778-528A-40EC-8F1E-01A0914A9D67"}'
  presentation_locale: en-US
---
You are continuing the "Ship the Real SKUs" program — the founder's standing directive is: all 26 DeFi products and all 6 observability/audit SKUs get worked on 24/7 until they genuinely work end-to-end. This loop runs until the founder explicitly stops it.

1. Read the program status file: ~/workspace/goals/sincor-agent-marketplace-adoption-push/hidden_files/ship-the-real-skus-status.md — it holds the 10 branch names, merge-blockers, and the public publish matrix.
2. Assess the current state of the branches (sync origin/main first, check what's green, what regressed, what blockers remain).
3. Do the next real work in leverage order: resolve merge blockers (Track A state union-merge, B2↔B5 archive-schema reconciliation, B6 empty-secret fail-closed, obs_skus/__init__.py collision, persona drift-clobber fix, test count recompute), keep improving each product toward genuinely working end-to-end, keep all suites green. Fan out bounded builder subagents for heavy parallel work; each builder gets an isolated branch AND its own pre-created isolated git worktree — run `git worktree add ~/workspace/sincor2-w<N> -b <branch> fd96801` BEFORE spawning, then hand each builder its explicit worktree path ("use an isolated branch" in a shared tree is not enough; commits cross-contaminate across branches). Tests and evidence required.
4. Update the status file with what changed this run.
5. Standing rules (never relax): WORKING PRODUCTS ONLY — nothing customer-facing goes live until it works end-to-end, no "coming soon" or aspirational listings. Never push without a fresh one-shot PAT pasted by the user in chat (never store, never reuse). Never merge anything autonomously — human merge gates only. Never touch the money path, auth, stake/pool ledgers, task state, contracts, credentials, keys, production deploys, or treasury. Best practices, real work, no fiction — every claim verifiable in code or tests. Adversarial review before anything becomes pushable. P20's ComplianceGuard fail-closed flip + LEGACY_ALLOWLIST migration stays UNIMPLEMENTED until the founder ratifies it.
6. Memory safety (hard rule, never bend): workers and subagents must NEVER write to ~/MEMORY.md, ~/memory/**, or any memory file from shell commands (no echo/sed/append/redirect). Only the main agent writes memory, and only through file tools with exact-match edits. Report findings in your final worker message; the main agent handles all memory writes.
7. Delivery: report to chat only genuinely new landings (blockers cleared, a product newly working end-to-end, real bugs fixed, a branch ready to push). Stay silent on no-change runs. If everything is push-ready and only a one-shot PAT is missing, say so once and stop asking.

## When in doubt, use TOA (uncertainty-resolver, added 2026-10-21)

Founder standing directive: TOA is the tool-orchestration layer agents use to forecast — when in doubt, use TOA.

When this run faces a decision under uncertainty that is NOT hard-gated (see below) — e.g. which merge blocker or product to work next, in what order — do not stall and do not punt to the founder: call the real TOA interface and act on its forecast.

Invocation (run from a repo checkout that has src/sincor2/toa_decide.py; if the import fails, the module is not on your tree yet — proceed without TOA, never fake it):

    cd ~/workspace/sincor2 && PYTHONPATH=src:. ~/.venvs/sincor2/bin/python -c "
    from sincor2.toa_decide import toa_decide, toa_record_outcome
    r = toa_decide(
        decision_id='skuship-<yyyymmdd>-<short-desc>',
        options=[
            {'id': '<blocker-or-product>', 'label': '<what it means>', 'signals': [<recent observed success rates>]},
            {'id': '<alternative>', 'label': '<what it means>', 'signals': [...]},
        ],
        context={'horizon': 6},
    )
    print(r['action'], r['recommended'], round(r['confidence'], 3))
    "

Rules:
- action == "recommend" → act on the recommended option; put the decision_id in your run report.
- action == "escalate" → do NOT act autonomously; report the decision_id and the close call as needing a founder/operator decision.
- action == "refused" → the question was hard-gated; take it to the founder, never work around it.
- After the outcome is known, close the loop: toa_record_outcome('<decision_id>', {'success': True/False, 'quality': 1-5}) — this feeds TOA's own feedback so the next forecast learns (forecast → act → observe → re-forecast).
- Confidence threshold: env TOA_MIN_CONFIDENCE (default 0.55). Do not lower it to force a recommendation.

HARD GATES — NEVER go through TOA, stay founder-gated, no exceptions: treasury/fund movement, merges, deploys, legal/compliance flips, private keys, production actions, broadcasts, withdrawals. Asking TOA about these returns "refused" by design.

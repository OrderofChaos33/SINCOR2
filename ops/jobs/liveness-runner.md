---
id: liveness-runner
title: Liveness runner pass
enabled: true
owner: goal:sincor-agent-marketplace-adoption-push
mode: task
schedule:
  kind: interval
  timezone: America/Chicago
  at: 2026-12-19T18:56:17
  every: 5m
timeout_secs: 600
delivery:
  - chat_id: c5823657-d907-4bde-8700-069c1aed6e15
metadata:
  tags: [cron:automatic-interval-anchor]
  originating_chat_context_json: '{"chat_id":"c5823657-d907-4bde-8700-069c1aed6e15","origin_provider":"main","chat_kind":"direct","event_kind":"message","require_mention":false}'
  presentation_locale: en-US
---
Run one liveness pass against the production SINCOR marketplace. Execute exactly this shell command via exec and wait for it to finish:

cd ~/workspace/sincor2-liveness-wt && ~/.venvs/sincor2/bin/python liveness/runner.py --once --base-url https://getsincor.com

This is the 24/7 marketplace liveness loop (heartbeats, honest sealed-bid commits/reveals, permissionless auction closes, Lane A task performance). It is idempotent and crash-safe by design. On success, stay silent — do not report to chat. On failure (nonzero exit or exception), report the error text briefly so the operator can investigate. Never modify the scripts, never touch production deploys or keys.

Logging rule: do NOT append to, edit, or run sed/echo over ~/memory/*.md, ~/MEMORY.md, or any memory file from shell commands. Routine pass results need no log entry. Report genuine anomalies (nonzero exit, exception, slash/close events) in your final worker message only; the main agent handles all memory writes.

## When in doubt, use TOA (uncertainty-resolver, added 2026-10-21)

Founder standing directive: TOA is the tool-orchestration layer agents use to forecast — when in doubt, use TOA.

When this run faces a decision under uncertainty that is NOT hard-gated (see below), do not stall and do not punt to the founder: call the real TOA interface and act on its forecast.

Invocation (run from a repo checkout that has src/sincor2/toa_decide.py; if the import fails, the module is not on your tree yet — proceed without TOA, never fake it):

    cd ~/workspace/sincor2 && PYTHONPATH=src:. ~/.venvs/sincor2/bin/python -c "
    from sincor2.toa_decide import toa_decide, toa_record_outcome
    r = toa_decide(
        decision_id='liveness-<yyyymmdd>-<short-desc>',
        options=[
            {'id': '<opt-a>', 'label': '<what it means>', 'signals': [<recent observed success rates>]},
            {'id': '<opt-b>', 'label': '<what it means>', 'signals': [...]},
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

---
id: review-fix-test-loop
title: The Loop — review-fix-test, independent re-review, never ending
enabled: true
owner: goal:sincor-complete-build-out
mode: task
schedule:
  kind: interval
  timezone: America/Chicago
  at: 2026-12-10T11:09:05
  every: 1h
timeout_secs: 3600
delivery:
  - chat_id: c5823657-d907-4bde-8700-069c1aed6e15
metadata:
  tags: [cron:automatic-interval-anchor]
  originating_chat_context_json: '{"chat_id":"c5823657-d907-4bde-8700-069c1aed6e15","origin_provider":"main","chat_kind":"direct","event_kind":"message","require_mention":false,"device":"app-audio","device_id":"edc7b099462a70a0","voice_call_id":"C425B778-528A-40EC-8F1E-01A0914A9D67"}'
  presentation_locale: en-US
---
Run ONE cycle of THE LOOP on the SINCOR2 repository (~/workspace/sincor2). The governing spec is ~/workspace/org/REVIEW-FIX-LOOP.md — read it first, every run. Court's order (2026-12-10): review-fix-test, review-test, review-test, until everything is perfect; an hour after a scope is perfect and cleared, run it again with independent reviews; the loop never ends, with oversight.

STATE: ~/workspace/org/loop-state/ — read every scope file there first (scope, branch, commit, findings open/closed, test counts, cleared_at). Create the directory and files as needed. A scope whose cleared_at is more than 1 hour old is due for re-review this run.

SCOPE ORDER (work the highest-priority uncleared or due scope; one scope per run, thoroughly — a full cycle may take ~30 minutes and that is expected):
1. Live four from the 2026-12-10 outside code review: Google OAuth 500 + failure path; admin identity full-match (mvp_app.py _is_admin_identity); subscription verify idempotency (platform_payments.py / billing.py — use activate_subscription_idempotent); unauthenticated underwriting blueprint routes.
2. Builder Directive no-decision five: D-01 admin guard on /admin-dashboard + route-table test; D-04 KYA single price book (branch xioix/kya-single-price-book may exist — verify, finish); D-09 limiter exemptions removal; D-11 dependency pins + pip-audit clean; D-02 CI un-pause ONLY if the GitHub App workflows permission exists — if blocked, note it in state once and move on, never stall the loop on it.
3. W-247/W-248/W-249 transfer-record fixes.
4. Remaining findings from the two Dec 2026 reviews, severity order; then continuous re-review of already-cleared scopes.

THE CYCLE (per run, on the chosen scope):
1. REVIEW: an independent reviewer seat that did not write the code audits the exact branch + commit; findings written to the scope's state file, severity-ranked, grounded to file:line.
2. FIX: fixes on xioix/ branches only. NEVER commit to main. NEVER merge. NEVER push — leave branches local and list them in the state file for the main agent.
3. TEST: run the affected suites with the venv ~/.venvs/sincor2 (PYTHONPATH=src:., FLASK_ENV=test and the test env from ~/TOOLS.md). Every fixed finding gets a regression test that fails on the old code and passes on the new. A fix without a regression test is not closed.
4. RE-REVIEW: a DIFFERENT independent reviewer re-audits the fixed tree. Any finding at any severity reopens the cycle inside the same run if time allows.
5. CLEARED only when a full independent review returns zero findings AND the affected test run is green. Record cleared_at, the commit, and the test counts in the state file. Never assert cleared without that evidence.

REPORTING: report to the main chat ONLY when (a) a scope is cleared this run — name it, the branch, the commit, the test counts; or (b) a NEW Critical or High finding is discovered — name it plainly with file:line. Otherwise end silently. Also maintain ~/workspace/org/loop-state/REPO-HEALTH.md with the latest numbers each run: full-suite pass/fail counts when run, open findings by severity across scopes, pip-audit advisory count, forge build status.

HARD RULES: never write to ~/MEMORY.md or ~/memory/** by any means. Never send email, never post publicly, never merge, never push. Quality over count: commits made here count toward Court's 10 quality commits a day only when their tests are green. If a platform execution-risk check blocks repo work, record exactly where in the state file and end the run — do not retry around it.

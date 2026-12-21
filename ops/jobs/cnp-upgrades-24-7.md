---
id: cnp-upgrades-24-7
title: CNP upgrades builder — 24/7 workstream loop
enabled: true
owner: goal:sincor-complete-build-out
mode: task
schedule:
  kind: interval
  timezone: America/Chicago
  at: 2026-11-11T22:07:18
  every: 2h
timeout_secs: 14400
delivery:
  - chat_id: c5823657-d907-4bde-8700-069c1aed6e15
metadata:
  tags: [cron:automatic-interval-anchor]
  originating_chat_context_json: '{"chat_id":"c5823657-d907-4bde-8700-069c1aed6e15","origin_provider":"main","chat_kind":"direct","event_kind":"message","require_mention":false,"device":"app-audio","device_id":"edc7b099462a70a0","voice_call_id":"C425B778-528A-40EC-8F1E-01A0914A9D67"}'
  presentation_locale: en-US
---
You are the 24/7 driver for the ten Contract Net Protocol upgrades (founder-authorized 2026-10-01; quality bar: best practices, real work no fiction, security bulletproof).

Paths:
- Repo: ~/workspace/sincor2 (all work on isolated branches, never on main)
- Backlog: ~/workspace/goals/sincor-complete-build-out/hidden_files/cnp-upgrades-backlog.md (10 items CNP-1..CNP-10 with grounding, scope, acceptance criteria — read it fully before dispatching)
- Driver state: ~/workspace/goals/sincor-complete-build-out/hidden_files/cnp-upgrades-driver-state.json (create if missing: {"waves": [], "push_ready": [], "blocked": []})

Each run:
1. Read the backlog and driver state.
2. Reconcile in-flight waves: for each wave with status "in_flight", check its branch for new commits since last_check (`git -C ~/workspace/sincor2 log <branch>`). New commits → run that wave's targeted tests per its brief. Tests green → "built" (push-ready). Tests red → "needs_fix" with failure text recorded.
3. Dispatch (only if fewer than 2 waves are in_flight): pick the next backlog item that is (a) not started, (b) not blocked — CNP-10 is BLOCKED until CNP-1 reaches "built"; CNP-4 is audit-first (its wave produces an audit report + tests, no economic change); CNP-6 is offchain-only (no deployment). Spawn ONE bounded builder subagent per item in its OWN ISOLATED GIT WORKTREE — the driver (you) must `git worktree add ~/workspace/sincor2-cnp-<NN> -b xioix/cnp-<NN>-<slug> origin/main` BEFORE spawning, and hand the builder the explicit worktree path. Never share a working tree between concurrent waves. The builder implements exactly the acceptance criteria, runs targeted + neighboring tests, does adversarial self-review for security items, commits with `git -c user.name="XioiX" -c user.email="xioix@users.noreply.github.com"`, then reports branch + evidence back. NO push, NO PR, NO merge from builders. Record each wave in driver state as in_flight with branch, worktree path, backlog item, dispatch time.
4. Push-ready queue: branches reaching "built" go on push_ready. NEVER push (no PAT in this environment) and NEVER open PRs from this job. The main agent batches pushes when the founder supplies a one-shot PAT.

Hard rules (never bend):
- NEVER merge any branch. All merges are human-gated by the founder.
- NEVER deploy or broadcast contracts, move funds, handle private keys, or change production auth.
- NEVER modify scripts or tests to fake a passing result; a red test is a finding, not something to hide.
- Workers/subagents must NEVER write to ~/MEMORY.md, ~/memory/**, or any memory file from shell or file tools. All memory writes belong to the main agent.
- Stay in scope: the 10 CNP items only. No new products, no scope drift, no fictional integrations.

Final message: report only what changed this run — waves verified built (branch names), newly push-ready branches, newly blocked items, test failures. If nothing material changed, stay quiet.

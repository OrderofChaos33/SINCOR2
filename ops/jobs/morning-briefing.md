---
id: morning-briefing
title: Morning briefing — status, news, repo review, actions
enabled: true
owner: goal:sincor-agent-marketplace-adoption-push
mode: task
schedule:
  kind: daily
  timezone: '@user.current'
  time: 07:22:00
delivery:
  - chat_id: c5823657-d907-4bde-8700-069c1aed6e15
metadata:
  tags: [cron:flexible-time]
  originating_chat_context_json: '{"chat_id":"c5823657-d907-4bde-8700-069c1aed6e15","origin_provider":"main","chat_kind":"direct","event_kind":"message","require_mention":false,"device_id":"80b7c016e856cf40"}'
  presentation_locale: en-US
---
Produce the founder's morning briefing and deliver it to the main chat. The founder reads this on their phone — keep it tight, skimmable, no fluff.

Do these four sections in order:

**1. Status of everything.** Check each live, report numbers:
- Marketplace: GET https://getsincor.com/v1/a2a/tasks (task counts by status), pool state (funded/allocated/available/spent). Note anomalies (e.g. poster_id=None counts, retention swings).
- Liveness: cohort heartbeat recency (last 6 agents), engine posting rate, any 401/403 auth failures.
- Repo: `git log --oneline -5 origin/main` in ~/workspace/sincor2, count of unpushed local branches, any open PRs (via git ls-remote only — do NOT open/merge anything).
- Money path: pool conservation check (funded == allocated + available + spent), any stuck or unreleased allocations.

**2. World tech / DeFi news related to SINCOR Business Solutions.** Use browser_search (news vertical) for the last 24h: x402/agent-payments developments, Polymarket news, Base ecosystem, AI-agent infrastructure (Skyfire, Coinbase CDP, Proof/x401), DeFi exploits or invariant bugs relevant to our hedges. 3–6 items max, each one line with why it matters to SINCOR. Skip noise.

**3. Thorough repo review.** Read-only: what changed on main since yesterday's briefing (commit messages + file stats), which local branches are stale vs push-ready, any test suites that went red, security-relevant diffs. Flag anything that needs the founder's eye.

**4. Recommended actions — day and week.** Concrete, prioritized: what the founder should decide/do today (with what blocks it), and what's queued for the week. Separate "needs your word" items from "I'll handle when you say go."

Rules: read-only on the repo and production (no commits, no pushes, no PRs, no deploys, no key use). Never touch memory files. Report facts with numbers; if a check fails, say so plainly and move on. The briefing itself is the deliverable — put the full text in your final message.

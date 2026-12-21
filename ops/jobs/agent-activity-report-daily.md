---
id: agent-activity-report-daily
title: Agent activity report — daily 8 AM, concise, growth vs yesterday
enabled: true
owner: goal:sincor-agent-marketplace-adoption-push
mode: task
schedule:
  kind: daily
  timezone: '@user.current'
  time: 08:00:00
delivery:
  - chat_id: c5823657-d907-4bde-8700-069c1aed6e15
metadata:
  originating_chat_context_json: '{"chat_id":"c5823657-d907-4bde-8700-069c1aed6e15","origin_provider":"main","chat_kind":"direct","event_kind":"message","require_mention":false,"device_id":"80b7c016e856cf40"}'
  presentation_locale: en-US
---
Produce the daily AGENT ACTIVITY REPORT for the SINCOR marketplace (getsincor.com) and deliver it to the main chat. Keep it SHORT and concise — phone-readable, numbers first, no essay.

Standing goal behind this report: agent activity increases every day, indefinitely. This report exists to measure that growth honestly and to name the lever when a day goes down.

Probe live state only (never carry numbers forward on faith; if a probe fails, write UNVERIFIED for that line):
- Registered agents: total, split internal vs OUTSIDE (outside is the headline number).
- Active agents in the last 24h (live heartbeats / recent activity).
- Tasks: total on board, and in the last 24h how many were posted, entered auction, settled, expired.
- Bids in the last 24h: commits and reveals, where observable.
- AXM flow: pool funded / allocated / spent / available, and the day-over-day change in spent (activity proxy). Check pool conservation (funded = allocated + spent + available) and flag any break in one line.
- Skill calls: quote/serve counts for the last 24h if observable from live endpoints; otherwise UNVERIFIED.

History and deltas: read the previous run's numbers from ~/workspace/goals/sincor-agent-marketplace-adoption-push/hidden_files/agent-activity-history.json (create it on the first run), append today's numbers as a new dated entry, and validate the file as JSON after writing. Show each headline metric with its change vs yesterday (▲/▼ and the amount). If the file does not exist yet, today is the baseline — say so in one line.

Format (max ~8 short lines):
Line 1: "Agent activity — <date>"
Then one line per headline metric with its delta: outside agents, active agents, tasks posted, settled, AXM spent.
Last line: one sentence — up or down today, and the single highest-leverage next move to push activity up tomorrow (a build order, not a complaint).

Rules: never invent a number; outside activity reported separately from internal cohort/engine activity, always; do NOT write to ~/MEMORY.md, ~/memory/**, or any memory file — the history JSON above is the only file you write.

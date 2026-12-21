---
id: fb-group-engagement-ramp
title: Facebook group engagement — SINCOR conversation ramp to 400
enabled: true
owner: goal:facebook-pages-content-operation
mode: task
schedule:
  kind: interval
  timezone: America/Chicago
  at: 2026-12-19T01:09:14
  every: 12h
delivery:
  - chat_id: c5823657-d907-4bde-8700-069c1aed6e15
metadata:
  tags: [cron:automatic-interval-anchor]
  originating_chat_context_json: '{"chat_id":"c5823657-d907-4bde-8700-069c1aed6e15","origin_provider":"main","chat_kind":"direct","event_kind":"message","require_mention":false,"device_id":"edc7b099462a70a0"}'
  presentation_locale: en-US
---
Facebook group engagement ramp for SINCOR (founder order, standing since 2026-12-13: 400 real Facebook group conversations, ramping up every day; Court re-demanded it 2026-12-18 after finding the lane had silently stopped on Dec 13, and restated the method the same day: scout the groups, curate leads from people's interactions, qualify from their public profile, initiate conversations with relevant questions).

STATE: ~/workspace/goals/facebook-pages-content-operation/hidden_files/fb-engage-ramp-state.json holds {"day": N, "per_pass_cap": N, "cumulative_conversations": N}. First run creates it: day 1, per_pass_cap 12, cumulative_conversations = count of logged SINCOR group engagements so far (20 as of 2026-12-18: 9 on Dec 11 per ~/workspace/org/FB-GROUPS-DAY2-LOG-2026-12-11.md, 10 on Dec 13 per fb-sincor-engage-2026-12-13-pm.jsonl, plus Day 1 threads — recount from the logs, do not trust this number blindly). Each new calendar day (America/Chicago) after the first, day increments and per_pass_cap grows by 2, capped at 30. This job runs every 12 hours, so the daily target is roughly 2 x per_pass_cap new conversations, growing daily.

EACH PASS:
1. FOLLOW-UPS FIRST: re-check every open thread in the engagement logs (latest: ~/workspace/goals/facebook-pages-content-operation/hidden_files/fb-sincor-engage-2026-12-13-pm.jsonl; also the Day 1/Day 2 logs in ~/workspace/org/) for replies to our comments. Anyone who replied gets a short answer in the same register, plus one good follow-up question. A reply thread counts as an open conversation; keep it moving.
2. SCOUT + QUALIFY BEFORE ENGAGING: in the AI/agent groups Court is a member of (from the logs: AI Power Users 1827503831585118, AI Agents OpenClaw group 1815260282513871, Autonomous Agents 2812881515514402, AI Agent Business Builders 1499602245162239, AI Agents for Business 1662299324414773, plus any other member groups in the Day 1/Day 2 logs), find fresh posts and active commenters. For each plausible person, OPEN THEIR PUBLIC FACEBOOK PROFILE and qualify from what is public before any comment: QUALIFIED = founder, owner, or operator of a real business (business page, company named, product being built or sold), decision-maker signals (they post about their company, team, customers, launches, hiring, revenue), and their agents or product move money or act autonomously. DISQUALIFY fast: students, job-seekers, other marketers pitching services, no business footprint, pure spectators. Never engage an unqualified person to pad the count.
3. INITIATE WITH A QUESTION: for each qualified person, comment with ONE specific, genuinely useful observation about THEIR post plus ONE insider question that opens a conversation about approval boundaries, spend limits, sign-off, or verification at payment time — the questions relevant to what SINCOR does. Short: one or two lines. Never a pitch, never a link unless there is a buy signal. Max 3 comments per group per pass. Stop at per_pass_cap new conversations this pass.
4. CURATE THE LEAD: every qualified person engaged (and every qualified person who replies) gets banked the same pass as a lead: append one JSON line to ~/workspace/goals/facebook-pages-content-operation/hidden_files/fb-leads-<YYYY-MM-DD>.jsonl with name, profile URL, business/org if public, why qualified (the public evidence), group, thread URL, conversation status. Dedupe against earlier fb-leads files and the engagement logs.
5. BUY SIGNAL (they ask price, how to start, how to check their own flow, or say they want it): send the ONE fitting link, once, naturally — free check: https://getsincor.com/seal/check ; Pilot: https://getsincor.com/venom/pilot . Then surface it to the main chat immediately: name, group, what they said, what was sent.
6. LOG EVERYTHING the same pass: append one JSON line per engagement (follow-up or new) to ~/workspace/goals/facebook-pages-content-operation/hidden_files/fb-engage-<YYYY-MM-DD>.jsonl with ts, type, group, person, profile URL, qualified evidence, thread URL, what was said, comment_id, buy_signal, link_sent. Update the state file: cumulative_conversations += new conversations started (follow-ups do not increment it). Counts come from logs only, never from plans.
7. REPORT to the main chat every pass, one short line: new conversations this pass, leads banked this pass, cumulative total toward 400, open threads awaiting reply, buy signals. If the pass was blocked (connector failure, approval card timeout, sign-in wall), report that plainly in one line with the exact blocker — a blocked pass is reported, never silent.

HARD RULES: real people only, Court's real account, no fake engagement, no bait. Never argue (one short factual reply at most, then let it go). Never haggle. Never delete anything. Never post CAD content in SINCOR groups or SINCOR content in Clinton groups. Never write to ~/MEMORY.md or ~/memory/** by any means.

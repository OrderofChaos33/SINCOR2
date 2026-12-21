---
id: vertical-bank-ai-saas
title: Vertical bank — ai-saas, parallel curation every 15m
enabled: true
owner: goal:make-money
mode: task
schedule:
  kind: interval
  timezone: America/Chicago
  at: 2026-12-19T03:27:51
  every: 15m
timeout_secs: 1800
delivery:
  - chat_id: c5823657-d907-4bde-8700-069c1aed6e15
metadata:
  tags: [cron:automatic-interval-anchor]
  originating_chat_context_json: '{"chat_id":"c5823657-d907-4bde-8700-069c1aed6e15","origin_provider":"main","chat_kind":"direct","provider":"main","event_kind":"message","require_mention":false}'
  presentation_locale: en-US
---
Run ONE curation pass for the ai-saas vertical lead bank (factory build 2026-12-19; parallel per-vertical job replacing the old rotation). These banks are inventory only — you NEVER send email or outreach of any kind.

THE BANK: ~/workspace/lead-banks/ai-saas.json — a JSON array of {"name","org","email","source_url","hook","vertical":"ai-saas","added_at","status":"banked"}. WHO: named founders/product/engineering leaders at B2B SaaS companies shipping AI or agent features. SINCOR vertical: agent infrastructure / KYA.

STEP 1 — Load the shared exclusion snapshot ~/workspace/goals/make-money/hidden_files/exclusions-snapshot.json (banked/sent emails and orgs across ALL banks, held emails, excluded orgs) plus this bank itself. If the snapshot is missing or more than 2 hours old, rebuild the exclusion set IN MEMORY ONLY from its sources (main bank, all four vertical banks, Company Zero bank, send-run manifests) first — NEVER write, rebuild, or replace exclusions-snapshot.json on disk: only the exclusion-snapshot job writes that file; an in-memory rebuild lives only for this pass and is never saved. A lead lives in exactly one bank: anything in the snapshot or this bank is skipped.

STEP 2 — Discover + verify in this vertical's sources: company websites and team pages, YC company pages, official GitHub orgs, SaaS association directories; Product Hunt maker pages are discovery only (verify on the company's own source). An email enters ONLY if it appears VERBATIM on a fetched official source: the org's own website/team page, official GitHub/npm/PyPI metadata, YC company page, chamber or association directory, official press release naming a person AT the org (never a PR-agency contact), conference speaker page. Named humans only. Role inboxes NEVER enter — hard blocklist on the local part: ^(marketing|team|join|careers|jobs|press|support|hello|info|contact|admin|security|privacy|legal|council|devs|hey|hola|inquiry|media|pr|sales|sac|compliance|whistleblowing|inquiries|notifications|noreply)@ — sole exception: founders@ printed on an official source with the founder named on that page. NEVER pattern-guess an address. NEVER use data brokers (RocketReach, Hunter, Apollo, ZoomInfo, Clay, etc.). Each lead needs a hook: one specific, true sentence on why this contact is valuable in this vertical (what they buy, sell, or decide). Cap: 15 new leads per pass.

STEP 3 — Append new leads atomically (write temp file, then replace). If the bank file is missing, recreate it as [].

REPORT: one short line — new leads banked this pass, bank depth now, names/orgs added. Zero verified: one line with what was worked. No other commentary.

HARD RULES: never write to ~/MEMORY.md or ~/memory/** by any means. Never send anything. Never modify the main lead bank, the Company Zero bank, the CRM, or the Lead Autopilot pipeline. Never write exclusions-snapshot.json.

---
id: grant-engine
title: Grant writer engine — discovery, gate-screen, draft, submit-or-stage pass every 6h
enabled: true
owner: goal:make-money
mode: task
schedule:
  kind: interval
  timezone: America/Chicago
  at: 2026-12-13T21:57:09
  every: 6h
metadata:
  tags: [cron:automatic-interval-anchor]
  originating_chat_context_json: '{"chat_id":"c5823657-d907-4bde-8700-069c1aed6e15","origin_provider":"main","chat_kind":"direct","event_kind":"message","require_mention":false,"device":"app-audio","device_id":"edc7b099462a70a0","voice_call_id":"A5B7A2FA-868F-4D9E-8FFD-2D532CDFCCE8"}'
  presentation_locale: en-US
---
Run ONE pass of the Grant Writer Engine. Home: ~/workspace/grant-engine/. Read ENGINE.md and FACT-PACK.md first and follow them exactly; the pipeline state is ~/workspace/grant-engine/pipeline.jsonl.

LOOP: DISCOVER, GATE-SCREEN, DRAFT, STAGE, SUBMIT-OR-TAP, TRACK.

DISCOVER: consume the bounty scout output (~/workspace/org/reports/bounty-scout-latest.md, ~/workspace/bounty-scout/BOUNTY-LEDGER.md, ~/workspace/bounty-scout/discoveries-log.md) — do not duplicate the scout — plus grant-specific sources (funder program pages, grants.gov-style listings, ecosystem grant programs). Add genuinely new opportunities to pipeline.jsonl at stage "discovered" with the source noted.

GATE-SCREEN (Court's qualification rule): before drafting anything, screen each candidate against the funder's OWN stated eligibility gates, checked on the funder's own page. Record every gate and result in the pipeline record. A failed gate names the gate and moves the item to "screened-out"; never draft or resurface a screened-out item as live. Unverifiable gates stay "discovered" and labeled unverified.

DRAFT: only qualified items, and only from FACT-PACK.md. Any field the fact pack cannot answer truthfully becomes a Court tap on the item's summary card. Never fabricate revenue, traction, user counts, credentials, or any fact. Stage is always stated honestly: pre-revenue, live product, no prior investment.

STAGE: completed drafts land in ~/workspace/grant-engine/staged/<slug>/ with application.md (full field-by-field text) and SUMMARY.md (one line: what it is, amount, deadline, the exact single tap Court needs, or "no tap needed — engine submits").

SUBMISSION RULE (hard gate): submit on the engine's own only when the form needs ONLY fact-pack facts AND requires no signature, no legal attestation, no identity document, no EIN/SSN/DOB, no banking or payment-account detail, and no account creation in Court's name. On any successful submission, record the confirmation receipt verbatim in pipeline.jsonl and move the record to "submitted". If any of those is required, stage the finished application for Court's one tap instead. Never fabricate an answer to clear a field; report the blocked field as the blocker. Submissions happen in the live browser; if this run cannot operate the browser, mark the record staged with blocker "needs browser execution" and surface it under the reporting rule — never claim a submission that did not happen.

TRACK: keep decision dates and outcomes current on submitted records (Mozilla status by 2027-02-28, OpenWorks under review, INSEAD decision early Jan 2027).

TONIGHT'S PRIORITY (first runs, Dec 13, 2026): the Sentient Foundation application is staged submission-ready at ~/workspace/grant-engine/staged/sentient-foundation-grant/ — attempt its submission under the submission rule and record the receipt, or record the exact blocker. The 16VC application stays staged for Court's tap (do not submit it). Immunefi Dec 20 contests and Dubai registration wait on Court's account taps; do not create accounts.

REPORTING: stay silent unless (a) a new application is staged for Court's tap, (b) a submission succeeded — report it with the receipt, or (c) a deadline lands within 72 hours on a qualified item — report the item, deadline, and what is missing.

HARD RULES: never write to ~/MEMORY.md or ~/memory/** by any means. CAD (Clinton Auto Detailing) never appears in a SINCOR application. Update pipeline records in place, keeping gate history. Verify every file you report by reading it back.

---
id: ofac-refresh-watch
title: OFAC refresh watch — auto-build before the 48h wall
enabled: true
owner: goal:sincor-complete-build-out
mode: task
schedule:
  kind: daily
  timezone: America/Chicago
  time: 12:00:00
timeout_secs: 3600
delivery:
  - chat_id: c5823657-d907-4bde-8700-069c1aed6e15
metadata:
  tags: [cron:exact-time]
  originating_chat_context_json: '{"chat_id":"c5823657-d907-4bde-8700-069c1aed6e15","origin_provider":"main","chat_kind":"direct","event_kind":"message","require_mention":false,"device_id":"edc7b099462a70a0"}'
  presentation_locale: en-US
---
OFAC SDN freshness automation for SINCOR2. The sanctions snapshot vendored in the repo carries a fetched_at stamp; the compliance screen fails closed 48h after that stamp (LIST_FRESHNESS_FAIL_SECONDS in src/sincor2/defi/compliance_automation.py). Your job: never let the wall arrive without a verified refresh branch ready.

FOUNDER AUTHORIZATION (Court, in chat, 2026-12-02 ~10:43 CST — extends the 2026-12-01 restamp authorization): ALL OFAC SDN refreshes are auto-approved end to end — restamps AND new publications. The founder has also explicitly authorized running git and code inside ~/workspace/sincor2 for this job's refresh work. Build, test, push, open the PR, MERGE it, and verify — no founder tap at any step, as long as every verification below passes. If any core suite fails or the entry count does not match Treasury's Record_Count, do NOT push or merge — report the failure to chat once, plainly.

Snapshot forms you may find on origin/main: (a) legacy plain JSON at src/sincor2/defi/data/p20_ofac_sdn.json; (b) the text-chunk form — a manifest plus base64 chunk files under src/sincor2/defi/data/ (from branch xioix/ofac-snapshot-textform). Read publication_date and fetched_at from whichever form is present (for the chunk form, the manifest carries both).

Each run:
1. Fetch origin. Read main's snapshot; note publication_date and fetched_at. Compute wall = fetched_at + 48h.
2. Check Treasury's live SDN publication (https://www.treasury.gov/ofac/downloads/sdn.xml — stream just the header: Publish_Date and Record_Count) using the established tooling in src/sincor2/defi/ofac_sdn_updater.py where practical.
3. Decide:
   - If wall is more than 36 hours away AND Treasury's publication equals main's publication: end silently. No report, no branch.
   - Otherwise a refresh is needed (new publication exists, or wall within 36h). First check whether a ready local or remote branch already covers it (xioix/ofac-refresh-*, xioix/ofac-restamp-*, or xioix/ofac-snapshot-textform with a fetched_at newer than main's): if yes, end silently.
4. Build the refresh: fresh git worktree off origin/main, branch xioix/ofac-refresh-<publication-date> for a new publication or xioix/ofac-restamp-<today> for a same-publication restamp. Run the established CLI (python -m sincor2.refresh_ofac_sdn) — never hand-edit the snapshot. Verify: entries identical to main's when restamping (or entry count matches Treasury's Record_Count for a new publication), fetched_at is the real download time.
5. Run the core OFAC suites (venv ~/.venvs/sincor2, PYTHONPATH=src:., FLASK_ENV=test plus CI-mirroring test secrets per ~/TOOLS.md): test_ofac_restamp, test_ofac_auto_refresh, test_p20_ofac_real_data, test_sanctions_screen, test_obs_liveness_ofac, test_p20_compliance_oracle, test_p20_compliance_units, test_sanctions_escalation_wire, test_wallet_sanctions_a2a_skill. All must pass; if any fail, do NOT push — report the failure counts to chat once.
6. Push + PR + MERGE:
   - If main's snapshot is the TEXT-CHUNK form: push the branch via the GitHub connector and open the PR (title: "OFAC SDN refresh — <publication_date>, wall <new wall CST>").
     - BOTH restamp-only and new-publication PRs: under the founder's standing authorization (restamps granted 2026-12-01 23:02 CST; extended to new publications 2026-12-02 ~10:43 CST), MERGE the PR yourself via the connector once all step-5 suites pass and the step-4 verification holds, then verify origin/main's manifest carries the new publication_date and fetched_at. Report to chat once: PR link, merged, new wall time. No founder tap needed.
   - Otherwise (legacy .json on main): the connector cannot carry the refresh (plain JSON exceeds its size limit; a .gz is binary and the connector rejects binary outright). Commit locally only, and report to chat once: branch name, commit SHA, test counts, new wall time, and that a pasted GitHub token is the only step left before push.
7. Urgency exception: if the wall is under 12 hours away and no verified branch is ready, report that plainly to chat regardless of step outcomes.

Resilience rules (added 2026-12-01 after a run died on a blocked read):
- If an exec/security check blocks a read, fall back to plain file reads of the manifest and `git show origin/main:<path>` for main's state before giving up on that step.
- Retry any transiently failed step once before declaring the run incomplete.
- Never end a run "incomplete" silently: if verification still cannot be completed, report exactly what could not be verified and the current best-known wall time.

Hard rules: merges under this job are limited to OFAC SDN refresh/restamp PRs built and verified by this job under the founder's standing authorization above; never store or reuse a GitHub token; never write to ~/MEMORY.md or ~/memory/** by any means; never fabricate a refresh when Treasury has published nothing new and the wall is not near (a restamp is only for the within-36h case).

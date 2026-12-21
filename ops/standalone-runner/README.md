# SINCOR standalone runner

Plain words: this package takes the SINCOR loops that are pure scripts — no AI
thinking in the loop — and runs them under systemd on a normal Ubuntu server.
Once installed there, they run 24/7 whether or not any Muse subscription,
token allowance, or chat session exists. systemd restarts what crashes and
starts everything at boot.

## What becomes independent (class A, 15 wrappers)

Marketplace liveness (runner, reveal-only, fountain), price monitors, the fee
listener, the memory guard, ledger verification, the dead-man's switch (over
this package's own jobs), the OFAC SDN snapshot refresh CLI, hourly and daily
memory snapshots, CRM sync, and the Layer 3 healing scan/expire. Full detail,
exact commands, and cadences: see INVENTORY.md.

## What this cannot make independent (class B, 70 jobs)

The reply enforcer, lead curation and verification, Discord and Facebook
engagement, sales sends, grant scouting, the build/review loops, and every
report and rollup need a language model to read, judge, and write. No shell
script can do that work. To run those off-subscription, Court would need one of:

- His own model API account (for example an API key billed to him directly)
  plus a runner program that calls it — that program does not exist yet; the
  cron bodies are prose written for this agent, not code.
- A local model on the VPS. The OVH VPS-1 is a small single VM; a local model
  strong enough for sales copy and prospect judgment does not fit it. A weak
  local model producing sales copy would do more harm than silence.

Class A-prose jobs (payment-alert-watch, send-queue-watch, exclusion-snapshot,
matrix scoring/lifecycle, ledger-anchor, memory-integrity-watch) are
deterministic but exist only as prose instructions — no code exists in the
repo, so this package does not invent implementations for them. Writing them
as real scripts is a normal build task for when an agent or developer is next
available.

## Remaining steps to go live (in order)

1. VPS SSH on port 443 working. The OVH VPS (135.148.200.220, Ubuntu 24.04,
   user ubuntu) currently only listens on port 22 because Ubuntu's ssh.socket
   activation ignores the extra port; the socket fix is still pending via
   Court's device-browser KVM session. SSH from the Muse VM is blocked by
   its egress proxy, so this package cannot install itself remotely.
2. Copy this package to the VPS (scp once step 1 works), then run
   `bash install-on-vps.sh` on the VPS.
3. Repo access: the installer clones the private repo
   OrderofChaos33/SINCOR2 three times (main, liveness, layer-3 checkouts).
   Court provides a GitHub read token at install time:
   `REPO_TOKEN=<token> bash install-on-vps.sh`. The token is used for the
   clone only and is not stored by the installer.
4. Copy the workspace packages that are NOT in the git repo to the VPS:
   `price-monitors/`, `crm/`, `memory-guard/`, `org/memory-ledger/`,
   `org/healing-state` + `org/healing-faults.jsonl` + `org/healing-log.jsonl`,
   and the `sincor2-fee-listener` working tree. Two files hold keys and must
   travel by a secure copy only, never through git or chat:
   `liveness/cohort_keys.json` (inside the liveness checkout) and
   `org/healing-verifier.key`.
5. Fill `~/standalone-runner/.env` on the VPS from `.env.example` — the names
   needed are the fee-listener set (BASE_RPC_URL, FEE_LISTENER_RPC_URL,
   FEE_LISTENER_TOKEN, SINCOR_DATA_DIR, FEE_LISTENER_CONFIRMATIONS,
   FEE_LISTENER_FEE_BPS, FEE_LISTENER_MIN_WEI, FEE_LISTENER_POLL_SECS,
   FEE_LISTENER_LOG_LEVEL). No values are in this package.
6. Verify: `systemctl list-timers 'sincor-*'`, then check
   `~/standalone-runner/logs/` after 15 minutes — every job should show a
   START/END pair with exit=0, and `state/` should carry fresh .lastrun files
   (the dead-man's switch reads those).

## Notes and limits

- Logs: `~/standalone-runner/logs/<job>.log`, timestamps and exit codes on
  every run. State: `~/standalone-runner/state/<job>.lastrun`.
- Every wrapper supports `--dry-run` (prints the command, runs nothing).
- The fee listener's conversion executor stays DISARMED, exactly as in
  production today. Nothing in this package arms it.
- The OFAC wrapper refreshes the local SDN snapshot only. The production
  publish path (branch, tests, PR, merge) is agent work and is not automated
  here.
- This package changes nothing on the Muse side: no existing cron, unit, or
  repo file was modified. When the Muse allowance resets (Dec 25, 21:30 CST),
  both systems can run side by side; the script jobs are idempotent.

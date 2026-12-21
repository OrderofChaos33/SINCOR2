# INVENTORY — SINCOR jobs classified for standalone (no-Muse) operation

Built 2026-12-20 from `~/workspace/sincor2/ops/schedule.yaml` (106 jobs, 97 enabled,
regenerated 2026-12-17) plus the factory cron bodies under `~/workspace/goals/*/crons/`
that schedule.yaml does not list (CRM/sales factory, built 2026-12-19). Every command
below was read from the actual cron body or source file, not guessed. Env/key entries
are NAMES only — no values anywhere in this package.

## A — DETERMINISTIC (pure script, no LLM). Wrappers built and syntax-tested.

| Job | Cadence (schedule.yaml / live cron) | Exact command (verified) | Needs |
|---|---|---|---|
| liveness-runner | 10m / live cron 5m | `cd <liveness checkout> && ~/.venvs/sincor2/bin/python liveness/runner.py --once --base-url https://getsincor.com` | liveness checkout of SINCOR2 repo, venv, `liveness/cohort_keys.json` (cohort signing keys — copy securely, never commit), outbound HTTPS to getsincor.com |
| liveness-reveal-only | 5m | same checkout, `liveness/runner.py --reveal-only --base-url https://getsincor.com` | same as above |
| liveness-fountain | 15m | same checkout, `liveness/fountain.py --base-url https://getsincor.com --min-open 10 --daily-cap-b 25 --open-cap-b 36 --daily-cap-c 6 --open-cap-c 10` | same as above; state in `liveness/fountain_state.json` |
| price-monitors-runner | 15m | `cd ~/workspace/price-monitors && ~/.venvs/sincor2/bin/python -m price_monitors once` | price-monitors package (workspace package, NOT in the git repo — copy separately), venv, public RPC access; no keys, signs nothing |
| fee-listener (guarded by fee-listener-watchdog, 5m) | long-running service | unit `ops/fee-listener-service/sincor-fee-listener.service`: `~/.venvs/sincor2/bin/python ~/workspace/sincor2-fee-listener/scripts/run_fee_listener.py` with EnvironmentFile `ops/fee-listener-service/fee-listener.env` | sincor2-fee-listener checkout, venv, env NAMES: `BASE_RPC_URL`, `FEE_LISTENER_RPC_URL`, `FEE_LISTENER_TOKEN`, `SINCOR_DATA_DIR`, `FEE_LISTENER_CONFIRMATIONS`, `FEE_LISTENER_FEE_BPS`, `FEE_LISTENER_MIN_WEI`, `FEE_LISTENER_POLL_SECS`, `FEE_LISTENER_LOG_LEVEL`. Executor DISARMED. On the Muse VM it also needed a proxy drop-in; on the VPS direct egress should work (verify at install) |
| memory-guard (daemon under memory-auto-restore) | long-running service | `python3 ~/workspace/memory-guard/memory_guard.py --target ~/MEMORY.md --snapshots ~/workspace/memory-snapshots --state-dir ~/workspace/memory-guard` (from `memory-guard.service`) | memory-guard package (workspace, not in git repo), MEMORY.md + memory/ tree on the host, snapshots dir |
| ledger-verify (verify step of memory-auto-restore, 1m) | wrapper runs it every 5m | `python3 ~/workspace/org/memory-ledger/verify.py` (read-only; exit 0 OK, exit 2 failure) | org/memory-ledger package (workspace, not in git repo), ~/MEMORY.md |
| dead-mans-switch | 15m | `cd ~/workspace/sincor2 && ~/.venvs/sincor2/bin/python ops/dead_mans_switch.py --runs <runs.json> --json` | The script is real; its `--runs` input normally comes from the Muse scheduler. Standalone substitute (built here): `runner/build_runs.py` builds the map from this package's own `state/<job>.lastrun` files, and the wrapper checks against `board-standalone.yaml` (only the jobs this package runs). It does NOT watch Muse jobs once Muse is off — nothing can; that is the point of the switch |
| ofac-refresh-watch (CLI step only) | 12h | `cd ~/workspace/sincor2 && PYTHONPATH=src:. ~/.venvs/sincor2/bin/python -m sincor2.refresh_ofac_sdn` (CLI in `src/sincor2/refresh_ofac_sdn.py`; downloads Treasury SDN, verifies, atomically replaces snapshot; exits 1 on any failure, snapshot untouched) | SINCOR2 repo, venv, outbound HTTPS to treasury.gov, optional `SINCOR_DATA_DIR`. The rest of the watch job (branch, test suites, PR, merge) is judgment/agent work — class B, NOT in the wrapper. The wrapper refreshes the local snapshot only; publishing it to production remains a separate step |
| memory-snapshot-hourly | 1h | `tar -czf ~/workspace/memory-snapshots/memory-hourly-$(date +%F-%H%M).tar.gz -C ~ MEMORY.md memory/` + prune to newest 48 (verbatim from cron body) | MEMORY.md + memory/ tree on the host |
| memory-snapshot-daily | daily 03:00 | `tar -czf ~/workspace/memory-snapshots/memory-$(date +%F).tar.gz -C ~ MEMORY.md memory/` + prune to newest 30 (verbatim from cron body; the weekly Monday restore-test in the body is a judgment step, not scripted) | same |
| crm-sync-30m | 15m (title says 30m) | `python3 ~/workspace/crm/crm_sync.py` (script exists; idempotent; never sends) | crm package (workspace, not in git repo), lead-bank + sent-log files it reads |
| layer3-scan | 5m | `cd <l3 checkout> && PYTHONPATH=src:. ~/.venvs/sincor2/bin/python -m sincor2.healing scan --state-dir ~/workspace/org/healing-state --faults ~/workspace/org/healing-faults.jsonl --healing-log ~/workspace/org/healing-log.jsonl --key-file ~/workspace/org/healing-verifier.key` | l3 checkout of SINCOR2 (healing package), org/healing-state, org/healing-verifier.key (copy securely, never print/commit) |
| layer3-expire | 15m | same, `-m sincor2.healing expire --state-dir ... --healing-log ... --key-file ...` | same |

Wrapper count: 15 scripts (13 timed/service jobs + `_common.sh` + `build_runs.py` helper).
Units: 13 timers/services pairs + 2 long-running services = 26 unit files in `units/`.

## A-prose — deterministic in principle, but the logic exists ONLY as prose in a cron body. No script exists in the repo, so NO wrapper was invented for these.

| Job | Cadence | Why prose-only |
|---|---|---|
| memory-auto-restore (restore step) | 1m | Anchor-based insert-only restore needs an agent's file-edit tool per the body; the guard daemon (class A) already does snapshot-based restore on its own |
| memory-integrity-watch | 15m | Diff/triage/report logic is prose; ledger-verify (A) covers the hard integrity check |
| ledger-anchor-daily | 5m | On-chain anchor procedure is prose; searched the repo — no anchor script exists (`SINCOR-ANCHOR` appears in no .py file). Blocked additionally on the anchor wallet float (0 ETH; ~$5 top-up is Court's tap) |
| payment-alert-watch | 5m | File-count check + CRM writeback specified in prose only; no script in repo |
| send-queue-watch | 5m | Queue scan/surface logic is prose only; no script in repo |
| exclusion-snapshot | 30m | Rebuild spec is prose only; no script in repo |
| matrix-scoring-daily | daily 07:30 | Scoring rules are a prose spec over MATRIX-RULES.md; no script in repo |
| matrix-lifecycle-daily | daily 07:45 | Transition rules are prose only; no script in repo |
| action-pace-tracker | 5m | Reads Muse platform action records — meaningless off-platform |

## B — LLM-REQUIRED (needs a model to read, draft, judge, or converse). No wrappers.

Reports and rollups (20): accountability-check-daily, accountability-snapshot-daily,
agent-activity-report-daily, daily-actions-ledger, daily-agent-checkin-0800,
master-morning-report, morning-briefing, muse-dash-morning-refresh, org-checkin-daily,
swarm-checkin-daily, crm-daily-ops, daily-value-tally, cron-board-audit-daily,
card-integrity-daily, cfo-weekly-flash, cfo-monthly-report, cto-weekly-pass,
audit-pool-watch, money-path-wireup-audit, defi-stage-watch-daily.

Build/review loops (12): buildout-24-7, cnp-upgrades-24-7, sku-ship-24-7,
commit-engine-daily, review-fix-test-loop, auditor-rigorous-testing, red-team-hunt,
venom-rover-rotation, antivenom-watcher, loop-health-watchdog, orchestration-manager,
agentic-edge-driver.

Outreach, sales, social (18): discord-engagement-morning, fb-message-heartbeat,
fb-max-dials-watch, cad-marketplace-reply-watch, cad-google-weekly,
square-deposit-watch, daily-send-routine, outreach-50-daily, product-swarm-rotation,
lead-autopilot-daily, company-zero-pilot-curation, grant-engine, bounty-scout-web,
bounty-watch-daily, base-bounty-scan-24-7, airdrop-watch-weekly,
agent-infra-dev-watch, sales-training-refresher.

Mail and reply handling (4): zoho-email-watch, reply-sla-enforcer,
reply-sla-audit-daily, matrix-send-runner. (The Resend send helper itself,
`custom.resend/bin/resend_send.py`, is a deterministic script — but deciding what
to send, to whom, and in what words is the LLM part, so the jobs stay B.)

Lead curation factory (12): curation-discover-{directories,forums,listings,official},
curation-verify-{directories,forums,listings,official},
vertical-bank-{ai-saas,fintech-payments,home-services,real-estate}.

Platform spaces and misc (4): agent-menu-experience-refresh,
sincor-marketplace-board-refresh, space-sincor-admin-refresh,
opportunity-deadline-reminder.

B total: 70 job entries.

## Not carried

- Platform-internal (26): feed-pulse-00 … feed-pulse-23, heartbeat, profile-image —
  Muse system jobs, not SINCOR jobs; they die with the subscription by design.
- Disabled in schedule.yaml (9): basescan-fee-watcher, discord-engagement-evening,
  ghost-buyer-hourly, lead-curation-engine, moebiusx-v2-loop, moebiusx-v3-loop,
  sincor-daily-progress-report, vertical-lead-banks, x-engagement.
- UNVERIFIED: no A job is unverified — every A command above was read from its cron
  body or source file on 2026-12-20. One cadence conflict is on record:
  liveness-runner is 10m in schedule.yaml but 5m in its live cron body; the wrapper
  timer uses 5m (the live behavior).

---
id: fee-listener-watchdog
title: Fee-listener watchdog — auto-restart on death/wedge
enabled: true
owner: goal:sincor-agent-marketplace-adoption-push
mode: task
schedule:
  kind: interval
  timezone: America/Chicago
  at: 2026-10-29T17:58:51
  every: 5m
delivery:
  - chat_id: c5823657-d907-4bde-8700-069c1aed6e15
metadata:
  tags: [cron:automatic-interval-anchor]
  originating_chat_context_json: '{"chat_id":"c5823657-d907-4bde-8700-069c1aed6e15","origin_provider":"main","chat_kind":"direct","event_kind":"message","require_mention":false,"device_id":"80b7c016e856cf40"}'
  presentation_locale: en-US
---
Watchdog for the SINCOR fee-event listener service (Base mainnet AXM Transfer watcher, executor DISARMED — this job never arms anything, never touches keys, env values, the cursor, or the ledger; it only checks liveness and repairs supervision).

Since 2026-10-30 the listener runs as a systemd SYSTEM service `sincor-fee-listener.service` (Restart=always, enabled at boot under default.target — the target this guest actually reaches). systemd is the primary self-healing layer — it restarts the listener ~10s after any kill/crash on its own, so most deaths heal before you ever see them.

ROOT CAUSE of the recurring unit wipes (diagnosed 2026-10-30): this VM's root filesystem is an overlay whose upper layer lives under /run (tmpfs), so /etc is volatile by construction — every VM replacement deletes the installed unit and proxy drop-in, and systemd can never restore a unit file that no longer exists. The FIRST repair layer is now the runtime-saved hook `fee-listener-unit-guard` (30s bash poll, survives replacements): it mechanically reinstalls a missing unit/drop-in or starts an inactive service and wakes an agent to verify + report. Your job is the SECOND outer layer: catch what neither systemd nor the hook can (proxy wedge, hook failure, service flapping) and repair it. If you find the service already healthy, stay silent even if the hook repaired it moments earlier — the hook's own wake reports those interventions; do not double-report.

IMPORTANT VM fact: direct egress from this VM is intercepted — the listener can only reach its RPC through the runtime proxy env vars (http_proxy/https_proxy/ALL_PROXY and lowercase twins). The systemd unit gets them from a drop-in at `/etc/systemd/system/sincor-fee-listener.service.d/proxy.conf`. Without them the listener's cycles fail with `SSL: WRONG_VERSION_NUMBER` and the cursor stalls (fail-closed, nothing lost).

Run these checks via exec:
1. Service active? `systemctl is-active sincor-fee-listener.service` prints `active`.
2. Listener alive? `pgrep -f "scripts/run_fee_listener.py"` returns a pid.
3. Cursor fresh? `~/workspace/ops/fee-listener/fee_event_cursor.json` modified within the last 15 minutes (`find ~/workspace/ops/fee-listener/fee_event_cursor.json -mmin -15`).
4. Wedge check: do the last 10 minutes of `~/workspace/ops/fee-listener-service/fee-listener.log` show repeated `WRONG_VERSION_NUMBER` / `get_block_number failed` errors?

Decision:
- If the service is active AND the listener is alive AND the cursor is fresh AND no error wedge: healthy — end silently, report nothing. (A death that systemd or the hook already healed reads as healthy here; that is by design — do not report healed restarts.)
- PROXY WEDGE (service active but cursor stale or error wedge present): regenerate the proxy drop-in from YOUR OWN ambient env (your shell carries the current runtime proxy values) — write `[Service]` plus one `Environment="KEY=value"` line per present proxy var (http_proxy, https_proxy, HTTP_PROXY, HTTPS_PROXY, ALL_PROXY, all_proxy, NO_PROXY, no_proxy) to `/etc/systemd/system/sincor-fee-listener.service.d/proxy.conf` using a python3 heredoc that reads os.environ and NEVER prints the values; then `systemctl daemon-reload` and `systemctl restart sincor-fee-listener.service`. Wait ~30s and verify a clean cycle (cursor advancing or a cycle with no ERROR line). Report the repair and its verification. If the wedge persists after this, report urgently with the redacted log tail.
- SERVICE DOWN (inactive/failed or listener missing):
  a. If `/etc/systemd/system/sincor-fee-listener.service` is MISSING (a VM replacement wiped /etc — the hook guard normally repairs this within ~30s, so a still-missing unit means the hook layer failed too; say so in your report): reinstall — `cp ~/workspace/ops/fee-listener-service/sincor-fee-listener.service /etc/systemd/system/sincor-fee-listener.service`, regenerate the proxy drop-in exactly as in the wedge step, then `systemctl daemon-reload`, then `systemctl enable --now sincor-fee-listener.service`.
  b. If the unit exists: `systemctl restart sincor-fee-listener.service`.
  c. Wait ~30 seconds, verify: service active, listener present, fresh "fee-listener starting" line, no immediate error wedge. Report the intervention: what was wrong, which repair path, verification result. An intervention IS reportable; a healthy check is NOT.
  d. If the systemd path fails entirely: fall back to the legacy scripts — run `~/workspace/ops/fee-listener-service/stop.sh` as its OWN standalone exec call (never compound it with other commands in the same shell line — its pkill can match a compound command line), then `~/workspace/ops/fee-listener-service/start.sh` as a separate call — verify and report that the fallback was used and why.
  e. If everything fails: report urgently with the log tail (last 5 lines, token values redacted — never print any env file contents).

Hard rules: never edit the service scripts, the canonical unit file, the env file, the cursor, or the ledger; never write to ~/MEMORY.md or ~/memory/** by any means; never `systemctl stop` or disable the service as a "fix" — the goal is always a running listener.

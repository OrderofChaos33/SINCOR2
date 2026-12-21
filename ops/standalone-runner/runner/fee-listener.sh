#!/usr/bin/env bash
# fee-listener.sh - standalone wrapper (no LLM)
DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
. "$DIR/_common.sh"
[ "${1:-}" = "--dry-run" ] && export SR_DRY_RUN=1
# Long-running: Base mainnet AXM Transfer fee-event listener. Executor DISARMED in code/config; this wrapper never arms anything.
if [ "${SR_DRY_RUN:-0}" = "1" ]; then echo "[dry-run] job=fee-listener cmd=$SR_PY $SR_WORKSPACE/sincor2-fee-listener/scripts/run_fee_listener.py"; exit 0; fi
cd "$SR_WORKSPACE/sincor2-fee-listener" && exec "$SR_PY" scripts/run_fee_listener.py >> "$SR_HOME/logs/fee-listener.log" 2>&1

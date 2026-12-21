#!/usr/bin/env bash
# ofac-refresh.sh - standalone wrapper (no LLM)
DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
. "$DIR/_common.sh"
[ "${1:-}" = "--dry-run" ] && export SR_DRY_RUN=1
cd "$SR_WORKSPACE/sincor2" && PYTHONPATH=src:. sr_run ofac-refresh "$SR_WORKSPACE/sincor2" "$SR_PY" -m sincor2.refresh_ofac_sdn

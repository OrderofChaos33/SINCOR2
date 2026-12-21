#!/usr/bin/env bash
# crm-sync.sh - standalone wrapper (no LLM)
DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
. "$DIR/_common.sh"
[ "${1:-}" = "--dry-run" ] && export SR_DRY_RUN=1
sr_run crm-sync "$SR_WORKSPACE/crm" python3 "$SR_WORKSPACE/crm/crm_sync.py"

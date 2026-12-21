#!/usr/bin/env bash
# price-monitors.sh - standalone wrapper (no LLM)
DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
. "$DIR/_common.sh"
[ "${1:-}" = "--dry-run" ] && export SR_DRY_RUN=1
sr_run price-monitors "$SR_WORKSPACE/price-monitors" "$SR_PY" -m price_monitors once

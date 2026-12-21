#!/usr/bin/env bash
# liveness-fountain.sh - standalone wrapper (no LLM)
DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
. "$DIR/_common.sh"
[ "${1:-}" = "--dry-run" ] && export SR_DRY_RUN=1
sr_run liveness-fountain "$SR_WORKSPACE/sincor2-liveness" "$SR_PY" liveness/fountain.py --base-url https://getsincor.com --min-open 10 --daily-cap-b 25 --open-cap-b 36 --daily-cap-c 6 --open-cap-c 10

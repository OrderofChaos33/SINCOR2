#!/usr/bin/env bash
# liveness-reveal-only.sh - standalone wrapper (no LLM)
DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
. "$DIR/_common.sh"
[ "${1:-}" = "--dry-run" ] && export SR_DRY_RUN=1
sr_run liveness-reveal-only "$SR_WORKSPACE/sincor2-liveness" "$SR_PY" liveness/runner.py --reveal-only --base-url https://getsincor.com

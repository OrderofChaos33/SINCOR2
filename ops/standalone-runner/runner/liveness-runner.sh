#!/usr/bin/env bash
# liveness-runner.sh - standalone wrapper (no LLM)
DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
. "$DIR/_common.sh"
[ "${1:-}" = "--dry-run" ] && export SR_DRY_RUN=1
sr_run liveness-runner "$SR_WORKSPACE/sincor2-liveness" "$SR_PY" liveness/runner.py --once --base-url https://getsincor.com

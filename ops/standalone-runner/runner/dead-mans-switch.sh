#!/usr/bin/env bash
# dead-mans-switch.sh - standalone wrapper (no LLM)
DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
. "$DIR/_common.sh"
[ "${1:-}" = "--dry-run" ] && export SR_DRY_RUN=1
"$SR_PY" "$DIR/build_runs.py" > /tmp/sr-dms-runs.json || exit 1
sr_run dead-mans-switch "$SR_WORKSPACE/sincor2" "$SR_PY" ops/dead_mans_switch.py --runs /tmp/sr-dms-runs.json --board "$DIR/../board-standalone.yaml" --json

#!/usr/bin/env bash
# layer3-scan.sh - standalone wrapper (no LLM)
DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
. "$DIR/_common.sh"
[ "${1:-}" = "--dry-run" ] && export SR_DRY_RUN=1
sr_run layer3-scan "$SR_WORKSPACE/sincor2-l3" env PYTHONPATH=src:. "$SR_PY" -m sincor2.healing scan --state-dir "$SR_WORKSPACE/org/healing-state" --faults "$SR_WORKSPACE/org/healing-faults.jsonl" --healing-log "$SR_WORKSPACE/org/healing-log.jsonl" --key-file "$SR_WORKSPACE/org/healing-verifier.key"

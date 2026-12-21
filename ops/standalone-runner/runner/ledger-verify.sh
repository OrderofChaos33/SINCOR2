#!/usr/bin/env bash
# ledger-verify.sh - standalone wrapper (no LLM)
DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
. "$DIR/_common.sh"
[ "${1:-}" = "--dry-run" ] && export SR_DRY_RUN=1
sr_run ledger-verify "$SR_WORKSPACE/org/memory-ledger" python3 "$SR_WORKSPACE/org/memory-ledger/verify.py"

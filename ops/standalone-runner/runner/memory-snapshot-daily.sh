#!/usr/bin/env bash
# memory-snapshot-daily.sh - standalone wrapper (no LLM)
DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
. "$DIR/_common.sh"
[ "${1:-}" = "--dry-run" ] && export SR_DRY_RUN=1
sr_run memory-snapshot-daily "$SR_WORKSPACE" bash -c 'mkdir -p "$1/memory-snapshots" && tar -czf "$1/memory-snapshots/memory-$(date +%F).tar.gz" -C "$2" MEMORY.md memory/ && ls -t "$1"/memory-snapshots/memory-*.tar.gz | tail -n +31 | xargs -r rm -- && tar -tzf "$(ls -t "$1"/memory-snapshots/memory-*.tar.gz | head -1)" | head -3' _ "$SR_WORKSPACE" "$HOME"

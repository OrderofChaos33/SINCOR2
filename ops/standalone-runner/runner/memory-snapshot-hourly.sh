#!/usr/bin/env bash
# memory-snapshot-hourly.sh - standalone wrapper (no LLM)
DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
. "$DIR/_common.sh"
[ "${1:-}" = "--dry-run" ] && export SR_DRY_RUN=1
sr_run memory-snapshot-hourly "$SR_WORKSPACE" bash -c 'mkdir -p "$1/memory-snapshots" && tar -czf "$1/memory-snapshots/memory-hourly-$(date +%F-%H%M).tar.gz" -C "$2" MEMORY.md memory/ && ls -t "$1"/memory-snapshots/memory-hourly-*.tar.gz | tail -n +49 | xargs -r rm -- && tar -tzf "$(ls -t "$1"/memory-snapshots/memory-hourly-*.tar.gz | head -1)" | head -3' _ "$SR_WORKSPACE" "$HOME"

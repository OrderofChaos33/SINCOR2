#!/usr/bin/env bash
# memory-guard.sh - standalone wrapper (no LLM)
DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
. "$DIR/_common.sh"
[ "${1:-}" = "--dry-run" ] && export SR_DRY_RUN=1
# Long-running: event-driven MEMORY.md watcher (inotify) + insert-only auto-restore.
if [ "${SR_DRY_RUN:-0}" = "1" ]; then echo "[dry-run] job=memory-guard cmd=python3 $SR_WORKSPACE/memory-guard/memory_guard.py --target $HOME/MEMORY.md --snapshots $SR_WORKSPACE/memory-snapshots --state-dir $SR_WORKSPACE/memory-guard"; exit 0; fi
exec python3 "$SR_WORKSPACE/memory-guard/memory_guard.py" --target "$HOME/MEMORY.md" --snapshots "$SR_WORKSPACE/memory-snapshots" --state-dir "$SR_WORKSPACE/memory-guard" >> "$SR_HOME/logs/memory-guard.log" 2>&1

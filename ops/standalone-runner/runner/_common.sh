#!/usr/bin/env bash
# _common.sh - shared wrapper plumbing for the SINCOR standalone runner.
# Sourced by every job wrapper. No LLM calls anywhere in this package.
# Config (override via environment or ~/standalone-runner/.env):
#   SR_HOME       package home        (default: $HOME/standalone-runner)
#   SR_WORKSPACE  workspace root      (default: $HOME/workspace)
#   SINCOR_VENV   python venv         (default: $HOME/.venvs/sincor2)
set -u
SR_HOME="${SR_HOME:-$HOME/standalone-runner}"
SR_WORKSPACE="${SR_WORKSPACE:-$HOME/workspace}"
SINCOR_VENV="${SINCOR_VENV:-$HOME/.venvs/sincor2}"
SR_PY="${SR_PY:-$SINCOR_VENV/bin/python}"
[ -f "$SR_HOME/.env" ] && { set -a; . "$SR_HOME/.env"; set +a; }
mkdir -p "$SR_HOME/logs" "$SR_HOME/state"
# sr_run <job-name> <workdir> <command...>
sr_run() {
  local job="$1"; local wd="$2"; shift 2
  local log="$SR_HOME/logs/$job.log"
  local ts; ts="$(date -Is)"
  if [ "${SR_DRY_RUN:-0}" = "1" ]; then
    echo "[dry-run] job=$job workdir=$wd cmd=$*"
    return 0
  fi
  echo "=== $ts START job=$job cmd=$*" >> "$log"
  ( cd "$wd" && "$@" ) >> "$log" 2>&1
  local rc=$?
  echo "=== $(date -Is) END job=$job exit=$rc" >> "$log"
  [ $rc -eq 0 ] && date -Is > "$SR_HOME/state/$job.lastrun"
  return $rc
}

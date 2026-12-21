#!/usr/bin/env bash
# install-on-vps.sh - install the SINCOR standalone runner on an Ubuntu host.
#
# Run this ON the target host (Court's OVH VPS, Ubuntu 24.04, user ubuntu),
# from inside a copy of this package:
#     cd ~/standalone-runner && bash install-on-vps.sh
#
# Idempotent: safe to re-run. It never prints secret values. It does NOT
# contain any credential. Two things must come from Court first:
#   1. A GitHub read token for the private repo OrderofChaos33/SINCOR2.
#      Export it before running:  REPO_TOKEN=<token> bash install-on-vps.sh
#      (If REPO_TOKEN is unset and the repo is already cloned, the clone
#      step is skipped; if unset and not cloned, the script stops and says so.)
#   2. ~/standalone-runner/.env filled from .env.example (names only there).
#
# Workspace packages that are NOT in the SINCOR2 git repo must be copied to
# this host separately (scp/rsync once SSH works): price-monitors/, crm/,
# memory-guard/, org/memory-ledger/, org/healing-*, sincor2-fee-listener
# state dir. The script warns about each missing one and continues.
set -euo pipefail

SR_HOME="${SR_HOME:-$HOME/standalone-runner}"
WS="${SR_WORKSPACE:-$HOME/workspace}"
VENV="${SINCOR_VENV:-$HOME/.venvs/sincor2}"
REPO_URL="https://github.com/OrderofChaos33/SINCOR2.git"
RUN_USER="$(id -un)"

echo "== SINCOR standalone runner installer =="
echo "home=$SR_HOME workspace=$WS venv=$VENV user=$RUN_USER"

# 1. System packages
if command -v apt-get >/dev/null 2>&1; then
  sudo apt-get update -qq
  sudo apt-get install -y -qq python3 python3-venv git curl tar >/dev/null
fi

# 2. Package in place (this script lives in the package root)
PKG_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
if [ "$PKG_DIR" != "$SR_HOME" ]; then
  mkdir -p "$SR_HOME"
  cp -a "$PKG_DIR"/. "$SR_HOME"/
  echo "copied package -> $SR_HOME"
fi
chmod +x "$SR_HOME"/runner/*.sh "$SR_HOME"/runner/*.py
mkdir -p "$SR_HOME/logs" "$SR_HOME/state" "$WS"

# 3. Repo checkouts: main tree, liveness tree, layer-3 tree (same repo,
#    three working copies so branch/worktree state never collides).
clone_or_update() {
  local dir="$1"
  if [ -d "$dir/.git" ]; then
    echo "repo present: $dir (leaving checkout as-is)"
  elif [ -n "${REPO_TOKEN:-}" ]; then
    git clone --quiet "https://x-access-token:${REPO_TOKEN}@github.com/OrderofChaos33/SINCOR2.git" "$dir"
    echo "cloned -> $dir"
  else
    echo "STOP: $dir missing and REPO_TOKEN not set. Re-run with REPO_TOKEN=<github read token>." >&2
    exit 1
  fi
}
clone_or_update "$WS/sincor2"
clone_or_update "$WS/sincor2-liveness"
clone_or_update "$WS/sincor2-l3"

# 4. Python venv (shared, from the repo's pinned requirements)
if [ ! -x "$VENV/bin/python" ]; then
  python3 -m venv "$VENV"
fi
"$VENV/bin/pip" install -q --upgrade pip
"$VENV/bin/pip" install -q -r "$WS/sincor2/requirements.txt"
echo "venv ready: $VENV"

# 5. Warn about workspace packages that do not live in the git repo
for p in price-monitors crm memory-guard org/memory-ledger; do
  [ -e "$WS/$p" ] || echo "WARNING: $WS/$p missing - copy it to this host separately (see README.md)."
done
[ -e "$WS/org/healing-verifier.key" ] || echo "WARNING: org/healing-verifier.key missing - layer3 jobs will fail until it is copied (secure copy, never via git)."
[ -e "$WS/sincor2-fee-listener" ] || echo "WARNING: sincor2-fee-listener checkout missing - fee-listener service will fail until present."
[ -e "$WS/sincor2-liveness/liveness/cohort_keys.json" ] || echo "WARNING: liveness/cohort_keys.json missing - copy it securely (it holds the liveness cohort keys; never commit it)."

# 6. .env
if [ ! -f "$SR_HOME/.env" ]; then
  cp "$SR_HOME/.env.example" "$SR_HOME/.env"
  chmod 600 "$SR_HOME/.env"
  echo "created $SR_HOME/.env from .env.example - fill in the values (names are listed there)."
fi

# 7. systemd units (paths/user substituted for this host)
for u in "$SR_HOME"/units/*.service "$SR_HOME"/units/*.timer; do
  sed -e "s|__HOME__|$HOME|g" -e "s|__USER__|$RUN_USER|g" "$u" | sudo tee "/etc/systemd/system/$(basename "$u")" >/dev/null
done
sudo systemctl daemon-reload
sudo systemctl enable --now sincor-fee-listener.service sincor-memory-guard.service || true
for t in "$SR_HOME"/units/*.timer; do
  sudo systemctl enable --now "$(basename "$t")" || true
done

# 8. Status summary
echo "== status =="
systemctl list-timers 'sincor-*' --no-pager || true
systemctl --no-pager --plain status sincor-fee-listener.service sincor-memory-guard.service 2>/dev/null | grep -E '^(●| +Active:)' || true
echo "logs: $SR_HOME/logs/   state: $SR_HOME/state/"
echo "done."

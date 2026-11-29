#!/usr/bin/env bash
# Install/refresh EVERY farm-media systemd unit from this repo's systemd/ dir.
#
# Why this exists: the daemons are not part of the autopilot app deploy, so a
# freshly provisioned Sophia box came up with the code present and NOTHING
# running. Units drifted (some enabled, some not). This script is the single
# idempotent entry point so "are the daemons up?" is one command, not an audit.
#
# Usage:  sudo ./scripts/install_daemons.sh [--check]
set -euo pipefail

REPO_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
UNIT_SRC="$REPO_DIR/systemd"
UNIT_DST="/etc/systemd/system"
VENV="${FARM_MEDIA_VENV:-/opt/truesight_autopilot/.venv}"
CHECK_ONLY=0
[[ "${1:-}" == "--check" ]] && CHECK_ONLY=1

# Every unit this repo owns. Timers are enabled; their .service is pulled in by
# the timer, so enabling the .service as well would double-run.
TIMERS=(farm-media-intake.timer farm-media-publisher.timer farm-media-describe.timer)
SERVICES=(farm-media-daemon.service farm-media-archive.service)

if [[ ! -d "$UNIT_SRC" ]]; then
  echo "FATAL: $UNIT_SRC missing" >&2; exit 1
fi
if [[ ! -x "$VENV/bin/python" ]]; then
  echo "FATAL: no venv python at $VENV" >&2; exit 1
fi

echo "== units in repo =="
ls -1 "$UNIT_SRC"

if [[ "$CHECK_ONLY" == "1" ]]; then
  echo; echo "== installed / active =="
  rc=0
  for u in "${TIMERS[@]}" "${SERVICES[@]}"; do
    # `|| true` is load-bearing: under `set -e` a failed command
    # substitution assignment aborts the script, and the whole point of
    # --check is to inspect units that are NOT installed yet.
    en="$(systemctl is-enabled "$u" 2>&1 | head -1 || true)"
    ac="$(systemctl is-active  "$u" 2>&1 | head -1 || true)"
    printf "  %-34s enabled=%-10s active=%s\n" "$u" "$en" "$ac"
    [[ "$en" == "enabled" ]] || rc=1
  done
  echo; echo "== timer schedule =="
  systemctl list-timers --all --no-pager --no-legend 2>/dev/null | grep -i farm-media || true
  exit $rc
fi

echo; echo "== installing units =="
install -m 0644 "$UNIT_SRC"/*.service "$UNIT_SRC"/*.timer "$UNIT_DST"/
systemctl daemon-reload

echo "== enabling + starting =="
for u in "${SERVICES[@]}"; do
  systemctl enable "$u" >/dev/null 2>&1 || true
  # oneshot/worker units: start only if not already running
  systemctl is-active --quiet "$u" || systemctl start "$u" || true
  printf "  %-34s enabled=%s active=%s\n" "$u" \
    "$(systemctl is-enabled "$u" 2>&1|head -1 || true)" "$(systemctl is-active "$u" 2>&1|head -1 || true)"
done
for u in "${TIMERS[@]}"; do
  systemctl enable --now "$u" >/dev/null 2>&1 || systemctl restart "$u" || true
  printf "  %-34s enabled=%s active=%s\n" "$u" \
    "$(systemctl is-enabled "$u" 2>&1|head -1 || true)" "$(systemctl is-active "$u" 2>&1|head -1 || true)"
done

echo; echo "== done. next timer firings =="
systemctl list-timers --all --no-pager --no-legend 2>/dev/null | grep -i farm-media || true

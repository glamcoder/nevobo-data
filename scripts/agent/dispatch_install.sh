#!/bin/bash
# Install, inspect or remove the opt-in launchd poller for scripts/agent/dispatch.py.
# Usage: dispatch_install.sh install --i-approve-until <ISO datetime with offset>
#        dispatch_install.sh uninstall | status
# Docs: docs/local-dispatcher.md
set -eu
LABEL="com.hs11.dispatch"
HERE="$(cd "$(dirname "$0")" && pwd)"
REPO="$(cd "$HERE/../.." && pwd)"
PLIST="$HOME/Library/LaunchAgents/$LABEL.plist"
CONFIG="${HS11_DISPATCH_CONFIG:-$HOME/.config/hs11-dispatch/config.json}"
case "$CONFIG" in /*) ;; *) CONFIG="$(pwd)/$CONFIG" ;; esac
STATE_DIR="${HS11_DISPATCH_STATE_DIR:-$HOME/.local/state/hs11-dispatch}"
DOMAIN="gui/$(id -u)"

case "${1:-}" in
  install)
    [ "${2:-}" = "--i-approve-until" ] && [ -n "${3:-}" ] || {
      echo "install requires: --i-approve-until <ISO datetime with offset, e.g. 2026-12-12T08:00:00+01:00>" >&2; exit 2; }
    [ -f "$CONFIG" ] || { echo "missing config $CONFIG (see docs/local-dispatcher.md)" >&2; exit 2; }
    python3 - "$CONFIG" "$3" <<'PY'
import json, sys
from datetime import datetime, timezone
path, until = sys.argv[1], sys.argv[2]
dt = datetime.fromisoformat(until)
if dt.tzinfo is None:
    sys.exit("active-until must include a UTC offset")
if dt <= datetime.now(timezone.utc):
    sys.exit("active-until is not in the future")
cfg = json.load(open(path))
cfg["active_until"] = until
json.dump(cfg, open(path, "w"), indent=2)
print("active_until set to", until)
PY
    mkdir -p "$STATE_DIR" "$(dirname "$PLIST")"
    python3 "$HERE/render_plist.py" "$REPO" "$HOME" "$STATE_DIR" "$CONFIG" >"$PLIST"
    launchctl bootout "$DOMAIN/$LABEL" 2>/dev/null || true
    launchctl bootstrap "$DOMAIN" "$PLIST"
    echo "installed $PLIST (polls every 900 s until the active window ends)"
    ;;
  uninstall)
    if ! launchctl bootout "$DOMAIN/$LABEL" 2>/dev/null; then
      if launchctl print "$DOMAIN/$LABEL" >/dev/null 2>&1; then
        echo "bootout failed and $LABEL is still loaded; plist kept at $PLIST" >&2
        exit 1
      fi
    fi
    rm -f "$PLIST"
    echo "uninstalled $LABEL"
    ;;
  status)
    [ -f "$PLIST" ] && echo "plist present: $PLIST" || echo "plist absent"
    launchctl print "$DOMAIN/$LABEL" 2>/dev/null | head -20 || echo "not loaded"
    python3 "$HERE/dispatch.py" status --config "$CONFIG" || true
    ;;
  *)
    echo "usage: $0 install --i-approve-until <ISO> | uninstall | status" >&2; exit 2 ;;
esac

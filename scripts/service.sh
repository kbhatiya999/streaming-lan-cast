#!/usr/bin/env bash
# Start, stop or look at the installed helper service (launchd on macOS, systemd on Linux).
#   mise run start | stop | status
# The installer (installer/unix/install.sh) creates the service; this only switches it.
set -euo pipefail
SERVICE="streaming-lan-cast"
LABEL="com.fabriziosantidev.streaming-lan-cast"
PLIST="$HOME/Library/LaunchAgents/$LABEL.plist"
TOKEN_FILE="$HOME/.streaming-lan-cast/token"
MAC=0; [ "$(uname -s)" = Darwin ] && MAC=1

ask() {   # GET a control path; the token goes in on stdin so it never shows in the process list
  [ -r "$TOKEN_FILE" ] || return 1
  printf 'url = "http://127.0.0.1:9988/%s?token=%s"\n' "$1" "$(tr -d '\n' < "$TOKEN_FILE")" | curl -fsS --max-time 3 -K - 2>/dev/null
}
up() { ask ping >/dev/null; }
casting() { ask status | grep -qE '"casting": *true'; }
installed() {
  if [ "$MAC" = 1 ]; then [ -f "$PLIST" ]; else systemctl --user cat "$SERVICE.service" >/dev/null 2>&1; fi
}
loaded() { launchctl print "gui/$(id -u)/$LABEL" >/dev/null 2>&1; }

case "${1:-}" in
  status)
    installed || { echo "not installed (run: installer/unix/install.sh)"; exit 1; }
    up || { echo "installed, but not answering"; exit 1; }
    if casting; then echo "running, casting now"; else echo "running, nothing casting"; fi ;;
  start)
    installed || { echo "Not installed. Run: installer/unix/install.sh" >&2; exit 1; }
    if up; then echo "Already running."; exit 0; fi
    if [ "$MAC" = 1 ]; then
      loaded || launchctl bootstrap "gui/$(id -u)" "$PLIST"
      launchctl kickstart "gui/$(id -u)/$LABEL" >/dev/null
    else systemctl --user start "$SERVICE.service"; fi
    for _ in $(seq 1 30); do up && { echo "Running."; exit 0; }; sleep 0.5; done
    echo "Started, but it did not answer within 15 s." >&2; exit 1 ;;
  stop)
    if casting; then echo "Not stopped: something is casting to a TV. Stop the cast first." >&2; exit 1; fi
    if [ "$MAC" = 1 ]; then
      if loaded; then launchctl bootout "gui/$(id -u)/$LABEL" 2>/dev/null || true; fi
      for _ in $(seq 1 20); do loaded || break; sleep 0.5; done
      if loaded; then echo "It did not stop." >&2; exit 1; fi
    else systemctl --user stop "$SERVICE.service"; fi
    echo "Stopped. It starts again at your next login, or now with: mise run start" ;;
  *) echo "Usage: service.sh start|stop|status" >&2; exit 2 ;;
esac

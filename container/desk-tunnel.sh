#!/usr/bin/env bash
# Optional Cloudflare Tunnel connector. Serves the noVNC desktop
# (localhost:6080) at the configured hostname. The tunnel's ingress and the
# Cloudflare Access app in front of it live in Cloudflare, not here. x11vnc runs
# without a password, so never route 6080 anywhere without Access in front.
# hermes-start.sh calls this at boot. It starts only when the private token file
# exists:
#   ~/.barney/desk-tunnel.env  TUNNEL_TOKEN=... (mode 600, never commit).
# Use HTTP/2 so the connector can run without QUIC.
#
# Usage: desk-tunnel.sh [start|stop|restart|status|logs]
set -euo pipefail

ENV_FILE="${BARNEY_DESK_TUNNEL_ENV:-$HOME/.barney/desk-tunnel.env}"
SESSION=desk-tunnel
LOG=/tmp/cloudflared-desk.log

bin() {
  command -v cloudflared 2>/dev/null && return
  [ -x "$HOME/.local/bin/cloudflared" ] && { echo "$HOME/.local/bin/cloudflared"; return; }
  return 1
}

start() {
  local cf
  cf=$(bin) || { echo "cloudflared is not installed." >&2; exit 1; }
  grep -q '^TUNNEL_TOKEN=.' "$ENV_FILE" 2>/dev/null \
    || { echo "No TUNNEL_TOKEN in $ENV_FILE." >&2; exit 1; }
  if tmux has-session -t "$SESSION" 2>/dev/null; then
    echo "Already running."; return
  fi
  # cloudflared reads TUNNEL_TOKEN from the environment, so the token never
  # appears in the process list. Restart after a crash.
  tmux new-session -d -s "$SESSION" \
    "set -a; . '$ENV_FILE'; set +a; while :; do '$cf' tunnel --no-autoupdate --protocol http2 run >>'$LOG' 2>&1; echo \"cloudflared exited, restarting in 5s\" >>'$LOG'; sleep 5; done"
  echo "Started in tmux session '$SESSION'. Log: $LOG"
}

stop() {
  tmux kill-session -t "$SESSION" 2>/dev/null && echo "Stopped." || echo "Not running."
}

case "${1:-start}" in
  start) start ;;
  stop) stop ;;
  restart) stop; start ;;
  status)
    if tmux has-session -t "$SESSION" 2>/dev/null; then
      echo "running; registered connections in log: $(grep -c 'Registered tunnel connection' "$LOG" 2>/dev/null || echo 0)"
    else
      echo "not running"
    fi
    ;;
  logs) tail -n 50 "$LOG" ;;
  *) echo "Usage: $0 [start|stop|restart|status|logs]" >&2; exit 1 ;;
esac

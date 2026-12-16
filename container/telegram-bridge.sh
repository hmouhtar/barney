#!/usr/bin/env bash
# Launcher for Barney's Telegram bridge (/workspace/src/bridge): one forum
# topic per project folder, each a Claude Code session in that folder. It owns
# Barney's bot, so Hermes must keep platforms.telegram.enabled false.
# hermes-start.sh calls this at boot. Private state lives in ~/.barney-bridge:
#   config.env  bot token, group ID, allowed users (never commit)
#   claude-oat  optional `claude setup-token` token for Claude (never commit)
#   state.json  topic to folder map and each topic's Claude session
#   inbox/      files the user sent, by folder
# The image holds the Python dependencies; the code runs from the source mount,
# so `restart` applies a code change.
#
# Usage: telegram-bridge.sh [start|stop|restart|status|logs]
set -euo pipefail

HOME_DIR="${BARNEY_BRIDGE_HOME:-$HOME/.barney-bridge}"
PY="${BARNEY_BRIDGE_PYTHON:-/opt/barney-bridge/.venv/bin/python}"
SRC=/workspace/src/bridge
SESSION=telegram-bridge
LOG="$HOME_DIR/bridge.log"

start() {
  [ -x "$PY" ] || { echo "Missing bridge Python at $PY." >&2; exit 1; }
  grep -q '^TELEGRAM_BOT_TOKEN=.' "$HOME_DIR/config.env" 2>/dev/null \
    || { echo "No bot token in $HOME_DIR/config.env." >&2; exit 1; }
  if tmux has-session -t "$SESSION" 2>/dev/null; then
    echo "Already running."; return
  fi
  # Restart after a crash. The sed is a second guard: no log line may carry
  # the bot token. A long-lived `claude setup-token` token in claude-oat is
  # used instead of the shared login, which the Mac and the container renew in
  # turn, each ending the other's copy. Read on each start, never on the
  # command line.
  # Tools installed with `npm install -g` live in ~/.npm-global, on the home
  # volume, so they survive a container recreate. They come first in PATH so a
  # newer Codex there wins over the image's copy.
  tmux new-session -d -s "$SESSION" -c "$HOME_DIR" \
    "umask 077; unset TELEGRAM_BOT_TOKEN BARNEY_TELEGRAM_BOT_TOKEN; export PATH=\"\$HOME/.npm-global/bin:\$PATH\"; while :; do if [ -s '$HOME_DIR/claude-oat' ]; then export CLAUDE_CODE_OAUTH_TOKEN=\"\$(tr -d '[:space:]' < '$HOME_DIR/claude-oat')\"; else unset CLAUDE_CODE_OAUTH_TOKEN; fi; PYTHONPATH='$SRC' '$PY' -m barney_bridge 2>&1 | sed -u -E 's#bot[0-9]+:[A-Za-z0-9_-]{30,}#bot<redacted>#g' >>'$LOG'; echo \"bridge exited, restarting in 5s\" >>'$LOG'; sleep 5; done"
  echo "Started in tmux session '$SESSION'. Log: $LOG"
}

stop() {
  tmux has-session -t "$SESSION" 2>/dev/null || { echo "Not running."; return; }
  # SIGTERM lets the bridge tell busy topics that their turn stops and keep
  # waiting messages for the next start. Killing the tmux session skips that.
  local pid
  pid=$(pgrep -f -- '-m barney_bridge$' || true)
  if [ -n "$pid" ]; then
    kill -TERM $pid 2>/dev/null || true
    for _ in $(seq 1 30); do kill -0 $pid 2>/dev/null || break; sleep 0.5; done
  fi
  tmux kill-session -t "$SESSION" 2>/dev/null || true
  echo "Stopped."
}

case "${1:-start}" in
  start) start ;;
  stop) stop ;;
  restart) stop; start ;;
  status) tmux has-session -t "$SESSION" 2>/dev/null && echo "Running." || echo "Not running." ;;
  logs) tail -n 50 "$LOG" ;;
  *) echo "Usage: $0 [start|stop|restart|status|logs]" >&2; exit 2 ;;
esac

#!/usr/bin/env bash
set -euo pipefail

HERMES_HOME="${HERMES_HOME:-$HOME/.hermes}"
export HERMES_HOME

/opt/hermes/.venv/bin/python /workspace/src/container/hermes-bootstrap.py

AGY_AGENTS="$(agy agents 2>/dev/null || true)"
# All prompt sizes use native stdin; the old file-reader agent is not required.
if ! grep -q '^hermes-passthrough$' <<<"$AGY_AGENTS"; then
  hermes-antigravity setup
fi

# User plugins are opt-in. This provider only adds an inference backend, so it
# never receives permission to replace Hermes's built-in tools.
hermes plugins enable antigravity --no-allow-tool-override >/dev/null

# Docker publishes this port only on the Mac's loopback interface. Hermes still
# sees a non-loopback bind inside the container, so the bootstrap configures its
# required username/password provider before this process starts.
nohup hermes dashboard --host 0.0.0.0 --port 9119 --no-open --skip-build \
  >"$HERMES_HOME/logs/dashboard.log" 2>&1 &

# Barney's Telegram bridge. It starts only when its private config holds a bot
# token; Hermes must not poll that same bot.
if grep -q '^TELEGRAM_BOT_TOKEN=.' "$HOME/.barney-bridge/config.env" 2>/dev/null; then
  bash /workspace/src/container/telegram-bridge.sh start \
    || echo "[barney] WARNING: the Telegram bridge failed to start"
fi

# Remote desktop at the configured hostname. It starts only when its private
# token file exists.
if [ -f "$HOME/.barney/desk-tunnel.env" ]; then
  bash /workspace/src/container/desk-tunnel.sh start \
    || echo "[barney] WARNING: the desk tunnel failed to start"
fi

exec hermes gateway run --replace

#!/usr/bin/env bash
# Runs on every container start. Idempotent: safe to re-run.
#
# Everything Barney can edit lives in the /workspace/src mount; this script
# reads his runtime from there, falling back to the baked /opt/barney copies
# only if the mount is missing. So Barney improves himself by editing the
# mounted source, and a restart (not a rebuild) applies it.
set -uo pipefail

SRC=/workspace/src
[ -d "$SRC/channel" ]   && CHDIR="$SRC/channel"     || CHDIR=/opt/barney/channel
[ -d "$SRC/config" ]    && CFGDIR="$SRC/config"     || CFGDIR=/opt/barney/config

CLAUDE_DIR="$HOME/.claude"
mkdir -p "$CLAUDE_DIR/hooks" "$HOME/.barney"

# Log in and land in /workspace, not the near-empty home dir. Tailscale SSH opens
# a login shell (reads .bash_profile, not .bashrc), so bridge the two and cd from
# .bashrc for every interactive shell. Idempotent; guarded to interactive only so
# it never breaks scripts or `ssh host cmd`.
grep -qF 'barney: enter workspace' "$HOME/.bashrc" 2>/dev/null || cat >> "$HOME/.bashrc" <<'EOF'

# barney: enter workspace on interactive login
case $- in *i*) [ -d /workspace ] && cd /workspace ;; esac
EOF
grep -qF '.bashrc' "$HOME/.bash_profile" 2>/dev/null || cat >> "$HOME/.bash_profile" <<'EOF'
# barney: login shells source .bashrc so the workspace cd applies over SSH too
[ -f ~/.bashrc ] && . ~/.bashrc
EOF

# The mounted channel dir has no node_modules (they aren't checked in), so
# install them into the mount on first start. Skipped once present.
if [ ! -d "$CHDIR/node_modules" ]; then
  echo "[barney] installing channel deps into $CHDIR ..."
  ( cd "$CHDIR" && npm install --omit=dev --no-audit --no-fund >/dev/null 2>&1 ) \
    || echo "[barney] WARNING: channel npm install failed"
fi

# Sync agent config into the home volume Claude Code reads. Credentials and
# session history live elsewhere in ~/.claude and are untouched.
cp "$CFGDIR/settings.json" "$CLAUDE_DIR/settings.json" 2>/dev/null || true
cp "$CFGDIR/CLAUDE.md"     "$CLAUDE_DIR/CLAUDE.md"     2>/dev/null || true
cp "$CFGDIR"/hooks/*.py    "$CLAUDE_DIR/hooks/"        2>/dev/null || true
chmod +x "$CLAUDE_DIR/hooks/"*.py 2>/dev/null || true

# tmux reads this only when the server starts, so it must land before
# barney-session.sh creates the session below -- not after.
cp "$CFGDIR/tmux.conf"     "$HOME/.tmux.conf"          2>/dev/null || true

# Register the channel server, pointed at the mounted source so Barney's edits
# to server.mjs take effect on the next voice session.
# Re-register every start so the path tracks the mount (the home volume
# persists an old registration otherwise). remove-then-add; there is no --force.
claude mcp remove --scope user voicemode         >/dev/null 2>&1 || true
claude mcp remove --scope user voicemode-channel >/dev/null 2>&1 || true
claude mcp remove --scope user barney            >/dev/null 2>&1 || true
claude mcp add --scope user barney \
  -- node "$CHDIR/server.mjs" >/dev/null 2>&1 \
  && echo "[barney] channel server -> $CHDIR/server.mjs" \
  || echo "[barney] WARNING: failed to register channel server"

# Chrome DevTools MCP, attached to the visible Chrome on the Xvfb display.
if ! claude mcp list 2>/dev/null | grep -q '^chrome'; then
  claude mcp add --scope user chrome \
    -- npx -y chrome-devtools-mcp@latest --browser-url http://127.0.0.1:9222 \
    >/dev/null 2>&1 \
    && echo "[barney] registered chrome MCP" \
    || echo "[barney] WARNING: failed to register chrome MCP"
fi

# Docker-in-Docker: start Barney's own daemon so it's always-on. Needs root, so
# it goes through the narrow sudo rule to the baked starter. Backgrounded; the
# starter no-ops if the daemon is already running. Only if sudo+starter exist
# (i.e. the image was built with DinD).
if command -v sudo >/dev/null 2>&1 && [ -x /usr/local/sbin/barney-dockerd ]; then
  ( sudo -n /usr/local/sbin/barney-dockerd ) >/tmp/dockerd-start.log 2>&1 &
fi

# Virtual screen, VNC, Chrome, Kokoro. Backgrounded; idempotent.
/usr/local/bin/desktop.sh || echo "[barney] WARNING: desktop failed to start"

# Tailscale, always-on. Prefer the mounted script so Barney's edits apply on a
# restart; fall back to the baked copy.
TSSH="$SRC/container/tailscale.sh"; [ -f "$TSSH" ] || TSSH=/opt/barney/container/tailscale.sh
[ -f "$TSSH" ] && { bash "$TSSH" || echo "[barney] WARNING: tailscale failed to start"; }

# Voice session, always-on: bring Barney up automatically so a container restart
# or recreate (e.g. after adding a project mount) doesn't leave the phone talking
# to a dead endpoint. Backgrounded -- barney-session.sh spends ~40s answering the
# consent prompts, and container boot shouldn't wait on that. It no-ops if Claude
# isn't logged in yet. `./barney stop` still stops it when you want it quiet.
/usr/local/bin/barney-session.sh >/tmp/session-autostart.log 2>&1 &

# Persistent cron daemon. Unlike Claude Code's CronCreate (session-only, wiped on
# every barney-session restart), these jobs live on disk in /workspace/crons and
# survive session AND container restarts. Started here so it's always running,
# independent of the Claude session. A `barney-cron` shim on PATH lets Barney
# manage jobs; the runtime lives in the mounted source, so edits apply on restart.
if [ -f /workspace/src/container/barney-cron.py ]; then
  mkdir -p "$HOME/.local/bin"
  printf '#!/usr/bin/env bash\nexec python3 /workspace/src/container/barney-cron.py "$@"\n' > "$HOME/.local/bin/barney-cron"
  chmod +x "$HOME/.local/bin/barney-cron"
  pgrep -f "barney-cron.py daemon" >/dev/null 2>&1 || \
    python3 /workspace/src/container/barney-cron.py daemon >/tmp/barney-cron-start.log 2>&1 &
fi

# Re-apply the Telegram inbound-mirror patch. MUST run on every boot: the plugin
# cache is refetched on plugin updates, which silently reverts it, and a reverted
# patch fails silently -- inbound messages just start disappearing again (the
# plugin drops any message that arrives mid-turn). Idempotent; see
# container/telegram-relay-patch.py for the full explanation.
if [ -f "$SRC/container/telegram-relay-patch.py" ]; then
  python3 "$SRC/container/telegram-relay-patch.py" || \
    echo "[barney] WARNING: telegram relay patch failed - inbound messages may be dropped silently"
fi

exec "$@"

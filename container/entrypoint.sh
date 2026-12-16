#!/usr/bin/env bash
# Runs on every container start. Idempotent: safe to re-run.
#
# Everything Barney can edit lives in the /workspace/src mount; this script
# reads his runtime from there, falling back to the baked /opt/barney copies
# only if the mount is missing. So Barney improves himself by editing the
# mounted source, and a restart (not a rebuild) applies it.
set -uo pipefail

SRC=/workspace/src
mkdir -p "$HOME/.barney"

start_agy_keyring() {
  rm -f "$HOME/.barney/agy-dbus-address"
  if command -v dbus-launch >/dev/null 2>&1 && command -v gnome-keyring-daemon >/dev/null 2>&1; then
    eval "$(dbus-launch --sh-syntax)"
    AGY_KEYRING_PASSWORD="$HOME/.barney/agy-keyring-password"
    if [ ! -s "$AGY_KEYRING_PASSWORD" ]; then
      ( umask 077; python3 -c 'import secrets; print(secrets.token_hex(32), end="")' > "$AGY_KEYRING_PASSWORD" )
    fi
    chmod 600 "$AGY_KEYRING_PASSWORD"
    if KEYRING_ENV=$(gnome-keyring-daemon --unlock --components=secrets < "$AGY_KEYRING_PASSWORD"); then
      eval "$KEYRING_ENV"
      KEYRING_ENV=$(gnome-keyring-daemon --start --components=secrets)
      eval "$KEYRING_ENV"
      ( umask 077; printf '%s\n' "$DBUS_SESSION_BUS_ADDRESS" > "$HOME/.barney/agy-dbus-address" )
    else
      echo "[barney] WARNING: AGY OAuth keyring did not unlock" >&2
    fi
  fi
}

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

# SketchUp on the Mac, through sketchup/mcp_server.py. See docs/sketchup.md.
# Register it once in Claude's user scope, so every topic session gets it.
if command -v claude >/dev/null 2>&1 && ! grep -q '"sketchup"' "$HOME/.claude.json" 2>/dev/null; then
  claude mcp add --scope user sketchup -- python3 "$SRC/sketchup/mcp_server.py" >/dev/null \
    || echo "[barney] WARNING: could not register the SketchUp MCP server"
fi

# Reviewed Mac desktop tasks. The Mac installer supplies the local token.
if command -v claude >/dev/null 2>&1 && [ -f /workspace/.mac-helper/token ] && ! grep -q '"mac"' "$HOME/.claude.json" 2>/dev/null; then
  claude mcp add --scope user mac -- python3 "$SRC/mac/mcp_server.py" >/dev/null \
    || echo "[barney] WARNING: could not register the Mac helper MCP server"
fi

case "${BARNEY_RUNTIME:-hermes}" in
  hermes)
    # AGY OAuth uses Linux Secret Service. Keep one D-Bus session and unlock
    # its persisted keyring before Hermes starts.
    start_agy_keyring
    if command -v sudo >/dev/null 2>&1 && [ -x /usr/local/sbin/barney-dockerd ]; then
      ( sudo -n /usr/local/sbin/barney-dockerd ) >/tmp/dockerd-start.log 2>&1 &
    fi
    TSSH="$SRC/container/tailscale.sh"; [ -f "$TSSH" ] || TSSH=/opt/barney/container/tailscale.sh
    [ -f "$TSSH" ] && { bash "$TSSH" || echo "[barney] WARNING: tailscale failed to start"; }
    /usr/local/bin/desktop.sh || echo "[barney] WARNING: desktop failed to start"
    HERMES_START="$SRC/container/hermes-start.sh"
    [ -f "$HERMES_START" ] || HERMES_START=/opt/barney/container/hermes-start.sh
    exec bash "$HERMES_START"
    ;;
  legacy)
    echo "[barney] the legacy voice runtime was removed; set BARNEY_RUNTIME=hermes" >&2
    exit 1
    ;;
  cc-connect)
    echo "[barney] the cc-connect fallback runtime was removed; set BARNEY_RUNTIME=hermes" >&2
    exit 1
    ;;
  *) echo "[barney] invalid BARNEY_RUNTIME (use hermes)" >&2; exit 1 ;;
esac

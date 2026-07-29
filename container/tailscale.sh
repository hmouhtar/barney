#!/usr/bin/env bash
# Tailscale, always-on. Idempotent: safe to re-run on every container start.
#
# The container has no systemd and no /dev/net/tun, and we run as the unprivileged
# `node` user, so tailscaled runs in userspace-networking mode. All state lives in
# the /workspace mount -- the one place that survives a rebuild -- so the node
# keeps its identity across restarts AND image rebuilds.
#
# Auth: once tailscaled.state exists the daemon reconnects on its own from stored
# state and no key is needed. The stored authkey is only the fallback for a fresh
# state dir (e.g. someone wiped it); it lets the box rejoin the tailnet unattended.
set -uo pipefail

TSDIR=/workspace/.tailscale
SOCK="$TSDIR/tailscaled.sock"
AUTHKEY_FILE="$TSDIR/authkey"
HOSTNAME_TS="${BARNEY_TS_HOSTNAME:-barney}"

mkdir -p "$TSDIR"

alive() { pgrep -f "$1" >/dev/null 2>&1; }
ts() { tailscale --socket="$SOCK" "$@"; }

# 1. Daemon. Userspace networking; state + socket in the mount.
alive "tailscaled .*$TSDIR" || {
  nohup tailscaled \
    --tun=userspace-networking \
    --statedir="$TSDIR" \
    --socket="$SOCK" \
    >/tmp/tailscaled.log 2>&1 &
  # Wait for the local API socket before talking to it.
  for _ in $(seq 1 20); do [ -S "$SOCK" ] && break; sleep 0.25; done
}

# 2. Bring the node up if it isn't already logged in. Stored state makes this a
#    no-op reconnect after the first time; the authkey only fires on fresh state.
if ts status 2>&1 | grep -qi 'Logged out\|NeedsLogin\|stopped'; then
  UP_ARGS=(--ssh --hostname="$HOSTNAME_TS" --accept-dns=false)
  [ -r "$AUTHKEY_FILE" ] && UP_ARGS+=(--authkey="$(cat "$AUTHKEY_FILE")")
  ts up "${UP_ARGS[@]}" >/tmp/tailscale-up.log 2>&1 \
    && echo "[barney] tailscale up ok" \
    || echo "[barney] WARNING: tailscale up failed (see /tmp/tailscale-up.log)"
fi

# 3. Convenience: the CLI defaults to a root-owned socket path we can't use, so
#    point interactive shells at our socket. Idempotent append to the persisted
#    home volume's bashrc.
BASHRC="$HOME/.bashrc"
LINE="alias tailscale='tailscale --socket=$SOCK'"
touch "$BASHRC"
grep -qF "$LINE" "$BASHRC" 2>/dev/null || printf '\n# barney: talk to the userspace tailscaled\n%s\n' "$LINE" >> "$BASHRC"

# 4. Publish the channel on the tailnet: https://<hostname>.<tailnet>.ts.net -> :8790.
#    This is what makes the phone URL fixed -- re-asserted on every boot, and
#    re-applying an unchanged serve config is a harmless no-op. Serve + HTTPS must
#    be enabled once in the Tailscale admin console for the cert to provision.
ts serve --bg --https=443 http://127.0.0.1:8790 >/tmp/tailscale-serve.log 2>&1 \
  && echo "[barney] tailscale serve: https://$HOSTNAME_TS.<tailnet>.ts.net -> :8790" \
  || echo "[barney] tailscale serve not set (enable Serve+HTTPS in admin console; see /tmp/tailscale-serve.log)"

echo "[barney] tailscale: $(ts status 2>/dev/null | grep "$HOSTNAME_TS" | head -1 || echo 'not up')"

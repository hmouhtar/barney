#!/usr/bin/env bash
# barney-auth-sync - keeps the Barney container authenticated on the Max plan.
#
# OAuth in headless containers can't refresh reliably (a known, unfixed Claude
# Code limitation), so instead of letting the container refresh, we mirror the
# Mac's Keychain token into it on a schedule. Driven by the com.barney.authsync
# LaunchAgent every ~20 min.
#
# WHAT KEEPS THE KEYCHAIN TOKEN FRESH: your own use of Claude on this Mac. When
# you run Claude Code / the desktop app, it refreshes the Keychain token (~8h
# life) via the rotating refresh token. This script can't do that refresh itself:
# `claude -p` under launchd can't reach the Keychain (macOS blocks it - it either
# returns "Not logged in" or hangs on a hidden permission dialog), so an automated
# nudge is impossible here. Therefore: if you don't touch Claude on this Mac for
# ~8h, the Keychain token expires, and Barney will go dark until you open Claude
# again - at which point this script syncs a fresh token within one cycle (~20 min).
# (To remove that dependency entirely, switch to ANTHROPIC_API_KEY - never expires.)
#
# LaunchAgents run with a bare PATH, so everything here uses absolute paths.
set -uo pipefail

DOCKER=/usr/local/bin/docker
SECURITY=/usr/bin/security
CONTAINER=barney
CREDS=/home/node/.claude/.credentials.json
# Log next to the script. The LIVE copy runs from ~/.barney (outside macOS's
# TCC-protected Desktop, which blocks launchd); this keeps its log there too.
LOG="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)/auth-sync.log"

log() { echo "$(date '+%F %T') $*" >>"$LOG"; }
# Keep the log from growing forever.
[ -f "$LOG" ] && [ "$(wc -l <"$LOG" 2>/dev/null || echo 0)" -gt 2000 ] && tail -n 500 "$LOG" >"$LOG.tmp" && mv "$LOG.tmp" "$LOG"

# 1. Read the current token out of the login Keychain, and decide if it's still
#    fresh (unexpired). `security` CAN read the Keychain under launchd (unlike
#    `claude`), which is why the mirror works at all.
TOK=$("$SECURITY" find-generic-password -s "Claude Code-credentials" -w 2>/dev/null)
KCSTATE=$(printf '%s' "$TOK" | python3 -c '
import json,sys,time
try:
    o=json.load(sys.stdin); o=o.get("claudeAiOauth",o)
    if not o.get("accessToken"): print("none")
    elif o.get("expiresAt",0)/1000 > time.time() + 120: print("fresh")   # >2 min left
    else: print("stale")
except Exception:
    print("none")
' 2>/dev/null || echo none)

# Mirror the Keychain token into the container - but ONLY when it's fresh. Pushing
# a stale token achieves nothing and risks writing an expired file; when stale we
# leave the container as-is; the log tells you to open Claude.
# $1: a label for the log line, naming the runtime.
inject_token() {
  if [ "$KCSTATE" != fresh ]; then
    log "keychain token $KCSTATE - not injecting${1:+ ($1)}; open Claude on your Mac to refresh it"
    return
  fi
  TMP=$(mktemp)
  printf '%s' "$TOK" >"$TMP"
  if "$DOCKER" cp "$TMP" "$CONTAINER:$CREDS" >/dev/null 2>&1; then
    "$DOCKER" exec -u root "$CONTAINER" sh -c "chown node:node '$CREDS' && chmod 600 '$CREDS'" >/dev/null 2>&1
    log "token synced -> container${1:+ ($1)}"
  else
    log "error: docker cp failed"
  fi
  rm -f "$TMP"
}

[ "$KCSTATE" = none ] && log "no token in Keychain (Mac logged out?) - cannot sync"

# 2. Container up? If not, nothing to inject (entrypoint handles first-boot auth).
if [ "$("$DOCKER" inspect -f '{{.State.Running}}' "$CONTAINER" 2>/dev/null)" != "true" ]; then
  log "container not running - skipping"
  exit 0
fi

# 3. Mirror the token. The Claude Code CLI in the container reads this creds file:
#    the Telegram bridge runs the CLI alongside Hermes.
RUNTIME=$("$DOCKER" exec "$CONTAINER" printenv BARNEY_RUNTIME 2>/dev/null)
inject_token "${RUNTIME:-hermes}"

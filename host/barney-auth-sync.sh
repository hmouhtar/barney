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
# again - at which point this script auto-heals Barney within one cycle (~20 min).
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

if [ "$KCSTATE" = none ]; then
  log "error: no token in Keychain - is this Mac logged into Claude Code? skipping"
  exit 0
fi

# 2. Container up? If not, nothing to inject (entrypoint handles first-boot auth).
if [ "$("$DOCKER" inspect -f '{{.State.Running}}' "$CONTAINER" 2>/dev/null)" != "true" ]; then
  log "container not running - skipping"
  exit 0
fi

# 3. Health-check the container's creds BEFORE we overwrite. A dead session leaves
#    accessToken "" / expiresAt 0 (or an expired token) - a truthful, replay-proof
#    signal, unlike scraping the --continue-polluted TUI. Read it before step 4.
BROKEN=$("$DOCKER" exec "$CONTAINER" cat "$CREDS" 2>/dev/null | python3 -c '
import json,sys,time
try:
    o=json.load(sys.stdin); o=o.get("claudeAiOauth",o)
    print("ok" if o.get("accessToken") and o.get("expiresAt",0)/1000 > time.time() else "broken")
except Exception:
    print("broken")
' 2>/dev/null || echo unknown)

# 4. Inject the Keychain token - but ONLY when it's fresh. Pushing a stale token
#    achieves nothing and risks writing an expired file; when stale we leave the
#    container as-is and let the watchdog tell you to open Claude.
if [ "$KCSTATE" = fresh ]; then
  TMP=$(mktemp)
  printf '%s' "$TOK" >"$TMP"
  if "$DOCKER" cp "$TMP" "$CONTAINER:$CREDS" >/dev/null 2>&1; then
    "$DOCKER" exec -u root "$CONTAINER" sh -c "chown node:node '$CREDS' && chmod 600 '$CREDS'" >/dev/null 2>&1
    log "token synced -> container"
  else
    log "error: docker cp failed"
  fi
  rm -f "$TMP"
fi

# 5. Watchdog. A long-running claude reads its token once at startup and can't
#    refresh headlessly, so it must be restarted to pick up a fresh one.
#    - If the session is broken but the Keychain is FRESH, a restart WILL heal it
#      -> restart (short thrash floor only). This is what auto-heals Barney within
#      one cycle after you reopen Claude on your Mac.
#    - If the session is broken AND the Keychain is STALE, a restart is futile
#      (nothing fresh to hand it) -> don't thrash; tell you to open Claude.
#    - PROACTIVE: restart a >6h-old healthy session (only when the Keychain is
#      fresh) to renew its token BEFORE it expires, avoiding downtime.
#    barney-session.sh --force re-reads the token; --continue resumes the chat.
#    A HEAL restart also passes --healed so the session, once back up, answers any
#    channel message that failed during the auth gap (consumed off Telegram but
#    never replied to - see barney-session.sh's missed-message recovery block).
MIN_RESTART_GAP=600      # 10 min - thrash floor (KCSTATE=fresh already prevents restarting into a stale token)
MAX_SESSION_AGE=21600    # 6 h - pre-empt the ~8h token expiry
STAMP="$HOME/.barney/last-restart"
now_epoch() { python3 -c 'import time; print(int(time.time()))'; }
# $1: optional extra flag (e.g. --healed) passed through to barney-session.sh
restart() { "$DOCKER" exec -d "$CONTAINER" /usr/local/bin/barney-session.sh --force ${1:-} >/dev/null 2>&1; now_epoch >"$STAMP" 2>/dev/null; }

if ! "$DOCKER" exec "$CONTAINER" tmux has-session -t voice 2>/dev/null; then
  log "session down -> starting"
  "$DOCKER" exec -d "$CONTAINER" /usr/local/bin/barney-session.sh >/dev/null 2>&1
  now_epoch >"$STAMP" 2>/dev/null
else
  LAST=$(cat "$STAMP" 2>/dev/null || echo 0)
  RECENT=$([ "$(( $(now_epoch) - LAST ))" -lt "$MIN_RESTART_GAP" ] && echo 1 || echo 0)
  AGE=$("$DOCKER" exec "$CONTAINER" bash -lc 'ps -o etimes= -p $(pgrep -f "claude --continue" | head -1) 2>/dev/null | tr -d " "' 2>/dev/null)
  if [ "$BROKEN" = broken ]; then
    if [ "$KCSTATE" != fresh ]; then
      log "auth broken AND Keychain token expired too -> OPEN CLAUDE ON YOUR MAC to refresh; Barney auto-heals within ~20 min"
    elif [ "$RECENT" = 1 ]; then
      log "auth broken, restarted <10min ago -> waiting one cycle"
    else
      log "auth broken, fresh Keychain token available -> restarting to heal (+recover missed msgs)"; restart --healed
    fi
  elif [ "$BROKEN" = ok ] && [ "$KCSTATE" = fresh ] && [ -n "$AGE" ] && [ "$AGE" -gt "$MAX_SESSION_AGE" ] && [ "$RECENT" = 0 ]; then
    log "session age ${AGE}s > ${MAX_SESSION_AGE}s -> proactive restart before token expiry"; restart
  fi
fi

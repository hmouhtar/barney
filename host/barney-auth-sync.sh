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
  # Do NOT exit here. An empty Keychain only means we cannot INJECT a token; the
  # container keeps its own copy, which stays valid for hours afterwards. Step 5
  # still needs to run, because a session that has died must be restarted even
  # while the Mac is logged out, and that restart works fine on the container's
  # existing credentials. Exiting early here once left a dead session down for
  # 90 minutes with perfectly good creds sitting in the container (2026-08-20).
  # Step 4 is already guarded on KCSTATE=fresh, so nothing stale gets written.
  log "no token in Keychain (Mac logged out?) - cannot sync; still checking session health"
fi

# 2. Container up? If not, nothing to inject (entrypoint handles first-boot auth).
if [ "$("$DOCKER" inspect -f '{{.State.Running}}' "$CONTAINER" 2>/dev/null)" != "true" ]; then
  log "container not running - skipping"
  exit 0
fi

# 3. Health-check the container's creds BEFORE we overwrite. A dead session leaves
#    accessToken "" / expiresAt 0 (or an expired token) - a truthful signal.
#    Necessary but NOT sufficient on its own; see 3b. Read it before step 4.
BROKEN=$("$DOCKER" exec "$CONTAINER" cat "$CREDS" 2>/dev/null | python3 -c '
import json,sys,time
try:
    o=json.load(sys.stdin); o=o.get("claudeAiOauth",o)
    print("ok" if o.get("accessToken") and o.get("expiresAt",0)/1000 > time.time() else "broken")
except Exception:
    print("broken")
' 2>/dev/null || echo unknown)

# 3b. In-memory auth failure. Step 3 reads the creds FILE, which we ourselves keep
#     fresh every cycle, so it can report "ok" while the running claude is dead:
#     the process reads its token once at startup and can never re-read it, so a
#     token revoked mid-session (a host /login, or a routine rotation) leaves it
#     failing EVERY turn with "Please run /login / API Error: 403 Request not
#     allowed" while the file on disk looks perfect. Barney stays alive, keeps
#     consuming Telegram messages, and can answer none of them. File state cannot
#     see this.
#
#     Do NOT grep the pane for this. `tmux clear-history` only wipes scrollback;
#     a --continue resume RE-RENDERS the old conversation into the pane, so the
#     previous generation's 403 lines reappear on a perfectly healthy session and
#     a pane grep restarts it forever. Verified the hard way on 2026-08-11.
#
#     Use the transcript instead, and compare timestamps against the process's
#     own start time: replayed entries keep their ORIGINAL timestamps, so only a
#     403 written by the CURRENT generation can be newer than its start. Match
#     Claude Code's auth banner, not a bare "403", which Barney legitimately
#     prints while debugging someone else's API.
AGE=$("$DOCKER" exec "$CONTAINER" bash -lc 'ps -eo etimes=,comm=,args= | awk "\$2==\"claude\" && /claude --continue/ {print \$1; exit}"' 2>/dev/null)
TRANSCRIPT=$("$DOCKER" exec "$CONTAINER" bash -lc 'ls -t /home/node/.claude/projects/-workspace/*.jsonl 2>/dev/null | head -1' 2>/dev/null)
AUTHFAIL=0
if [ -n "$AGE" ] && [ -n "$TRANSCRIPT" ]; then
  AUTHFAIL=$("$DOCKER" exec "$CONTAINER" tail -c 2000000 "$TRANSCRIPT" 2>/dev/null | AGE="$AGE" python3 -c '
import json,sys,os,time,datetime
start = time.time() - int(os.environ["AGE"])
hit = 0
for ln in sys.stdin:
    if "Please run /login" not in ln: continue      # cheap filter before parsing
    try: o = json.loads(ln)
    except Exception: continue                      # tail can clip the first line
    try:
        t = datetime.datetime.strptime(o.get("timestamp","")[:19], "%Y-%m-%dT%H:%M:%S") \
                .replace(tzinfo=datetime.timezone.utc).timestamp()
    except Exception: continue
    if t > start: hit = 1                           # newer than this process = real
print(hit)
' 2>/dev/null || echo 0)
fi

# 3c. Wedged interactive dialog. A usage-limit prompt blocks the entire TUI on a
#     keypress: same silent failure shape as 3b, but no restart is needed and a
#     restart would not clear it anyway. Option 1 is the safe, non-purchasing
#     choice ("Stop and wait for limit to reset") and is preselected, so confirm
#     with a BARE ENTER. Never send a digit: a mis-aimed "2" or "3" buys a plan
#     upgrade. Anything else modal is left alone and reported, not guessed at.
#
#     The pane IS the right source here, unlike 3b: a dialog is live UI state, not
#     conversation content, so a --continue replay cannot reproduce one. Read only
#     the visible pane, no scrollback, so a dismissed dialog cannot linger.
PANE=$("$DOCKER" exec "$CONTAINER" tmux capture-pane -p -t voice 2>/dev/null || true)
if grep -q "Stop and wait for limit to reset" <<<"$PANE"; then
  "$DOCKER" exec "$CONTAINER" tmux send-keys -t voice Enter >/dev/null 2>&1
  log "usage-limit dialog wedged the session -> dismissed with option 1 (stop and wait)"
elif grep -q "Enter to confirm" <<<"$PANE"; then
  log "warn: session is blocked on an unrecognised dialog -> needs a human; not answering it blind"
fi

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
#    "Broken" means EITHER signal fired: the creds file is dead (3), or the file
#    looks fine but the process is 403ing on every turn (3b). The second is the
#    one that used to go undetected for hours.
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
  AGE=$("$DOCKER" exec "$CONTAINER" bash -lc 'ps -eo etimes=,comm=,args= | awk "\$2==\"claude\" && /claude --continue/ {print \$1; exit}"' 2>/dev/null)
  if [ "$BROKEN" = broken ] || [ "$AUTHFAIL" = 1 ]; then
    # Name the signal that fired, so the log tells you WHICH failure you had.
    if [ "$AUTHFAIL" = 1 ]; then WHY="403 in transcript, creds file looked ok"; else WHY="creds file"; fi
    if [ "$KCSTATE" != fresh ]; then
      log "auth broken ($WHY) AND Keychain token expired too -> OPEN CLAUDE ON YOUR MAC to refresh; Barney auto-heals within ~20 min"
    elif [ "$RECENT" = 1 ]; then
      log "auth broken ($WHY), restarted <10min ago -> waiting one cycle"
    else
      log "auth broken ($WHY), fresh Keychain token available -> restarting to heal (+recover missed msgs)"; restart --healed
    fi
  elif [ "$BROKEN" = ok ] && [ "$KCSTATE" = fresh ] && [ -n "$AGE" ] && [ "$AGE" -gt "$MAX_SESSION_AGE" ] && [ "$RECENT" = 0 ]; then
    log "session age ${AGE}s > ${MAX_SESSION_AGE}s -> proactive restart before token expiry"; restart
  fi
fi

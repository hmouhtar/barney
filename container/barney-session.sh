#!/usr/bin/env bash
# Starts (or restarts) Barney's long-lived session inside the container.
#
# NOTE ON THE NAME: this launches the ONE Claude session that serves BOTH of
# Barney's channels - the phone/voice web app (server:barney) AND Telegram
# (the plugin). It used to be called voice-session.sh because voice came first,
# which was misleading: restarting "the voice session" restarts Telegram too,
# because they are two doors into a single Claude process. Hence barney-session.
#
# Claude runs under tmux so it survives your terminal closing -- the whole point
# is that you walk away and drive it from your phone. Self-contained: it answers
# the one-time consent prompts itself, so it works unattended (e.g. auto-started
# from the entrypoint on every container boot).
#
# Flags (any order):
#   --force    restart even if a session is already running
#   --healed   this restart followed a token re-auth; after the session is ready,
#              nudge Barney to answer any channel message that failed during the
#              auth gap (see the block at the end).
set -uo pipefail

SESSION=voice   # internal tmux id (kept stable; the channel server + watchdog key on it)

FORCE=0; HEALED=0
for arg in "$@"; do
  case "$arg" in
    --force)  FORCE=1 ;;
    --healed) HEALED=1 ;;
  esac
done

# Needs Claude Code to be logged in (auth lives in the barney-home volume). If it
# isn't, don't hang at a login prompt -- skip, and let `./barney login` set it up.
if [ ! -f "$HOME/.claude/.credentials.json" ]; then
  echo "[barney] not logged in - run './barney login'; skipping session"
  exit 0
fi

if tmux has-session -t "$SESSION" 2>/dev/null; then
  if [ "$FORCE" = 1 ]; then
    tmux kill-session -t "$SESSION"
  else
    echo "[barney] session already running (use --force to restart)"
    exit 0
  fi
fi

# Reap orphaned Telegram MCP servers before starting. Claude spawns the plugin's
# poller (`bun server.ts`) as a child, but a session that dies without a clean
# teardown leaves it reparented to init, where it spins at ~95% CPU forever. They
# accumulate one per failed start: three of them were burning over 200% CPU and
# most of the free memory on 2026-08-20, which made each subsequent start likelier
# to fail than the last. PPID 1 is the whole test: a poller belonging to a live
# session has that session as its parent, so it is never matched here.
for _pid in $(pgrep -f "bun .*server\.ts" 2>/dev/null); do
  [ "$(ps -o ppid= -p "$_pid" 2>/dev/null | tr -d ' ')" = "1" ] || continue
  kill -9 "$_pid" 2>/dev/null && echo "[barney] reaped orphaned telegram MCP server (pid $_pid)"
done

# Two channels, two doors onto the same session:
#   server:barney -- the phone. A live voice call: speech in, Kokoro out.
#   telegram      -- Anthropic's official channel plugin. Reaches you anywhere,
#                    needs no browser open, and survives the tunnel dropping.
# The Telegram plugin's MCP server runs on Bun, so Bun must be on PATH.
export BUN_INSTALL="${BUN_INSTALL:-$HOME/.bun}"
export PATH="$BUN_INSTALL/bin:$PATH"

# Keep Telegram from going deaf on restart. Its channel plugin runs a poller as an
# MCP server started with `bun install && bun server.ts`. If that startup exceeds
# Claude's default MCP budget (a cold `bun install`, a slow launch) the server is
# silently dropped and Telegram stops delivering while the session still looks
# healthy. Two guards: give MCP servers a generous startup budget, and pre-warm
# the plugin's deps so the install step is a no-op by the time Claude launches it.
export MCP_TIMEOUT="${MCP_TIMEOUT:-60000}"
TGDIR=$(ls -d "$HOME"/.claude/plugins/cache/claude-plugins-official/telegram/*/ 2>/dev/null | tail -1)
if [ -n "$TGDIR" ] && [ ! -e "$TGDIR/node_modules/.bin" ]; then
  perl -e 'alarm shift; exec @ARGV' 60 \
    bash -c "cd \"$TGDIR\" && \"$BUN_INSTALL/bin/bun\" install --no-summary" \
    >/tmp/telegram-preinstall.log 2>&1 || echo "[barney] telegram dep pre-warm skipped/timed out"
fi

# Resume the previous conversation for continuity across restarts. Guarded: only
# if a prior /workspace session exists, else --continue would error on a fresh
# box and the session wouldn't start. The main session is an orchestrator (see
# CLAUDE.md), so its context stays lean and resuming is cheap; it self-compacts
# when long. Durable memory lives in Claude Code's auto memory regardless, which
# loads itself at session start and so survives both compaction and a restart.
RESUME=""
ls "$HOME"/.claude/projects/-workspace/*.jsonl >/dev/null 2>&1 && RESUME="--continue"

tmux new-session -d -s "$SESSION" -x 200 -y 50 -c /workspace \
  "claude $RESUME --dangerously-load-development-channels server:barney \
          --channels plugin:telegram@claude-plugins-official \
          --dangerously-skip-permissions"

# Answer the one-time consent prompts (bypass permissions; development channels)
# so the session reaches its idle prompt with no human at the keyboard. This is
# what makes unattended auto-start work.
#
# Poll until the session reaches its ready prompt, not for a fixed stretch. The
# old 45s deadline assumed Claude renders its first prompt quickly, which stops
# being true as the resumed transcript grows: at 396MB the pane was still blank
# at 12s, and the consent prompt appeared only after the loop had already given
# up. Nothing then answered it, so the session sat on an unanswered prompt and
# never became usable (2026-08-20). The loop breaks as soon as the ready prompt
# appears, so a fast start still costs nothing; the ceiling is only a backstop
# for a session too large or too wedged to ever come up.
for _ in $(seq 1 60); do
  sleep 5
  pane=$(tmux capture-pane -p -t "$SESSION" 2>/dev/null || true)
  if grep -q "Yes, I accept" <<<"$pane"; then
    tmux send-keys -t "$SESSION" Down; sleep 1; tmux send-keys -t "$SESSION" Enter
  elif grep -q "local development" <<<"$pane"; then
    tmux send-keys -t "$SESSION" Enter
  elif grep -qE "Resume from summary|Resume full session" <<<"$pane"; then
    # --continue on a large session asks how to resume; take the summarized
    # (lighter) default so auto-start doesn't stall here.
    tmux send-keys -t "$SESSION" Enter
  elif grep -qE "bypass permissions on|Try \"|❯ " <<<"$pane"; then
    break   # reached the ready prompt
  fi
done

# Wipe scrollback so the host auth-watchdog, which greps this pane for "/login"
# to decide whether auth is broken, can't be fooled by lines from before this
# (healthy) start. Fresh generation => clean slate.
tmux clear-history -t "$SESSION" 2>/dev/null || true

# Missed-message recovery. On a re-auth HEAL restart, a channel message may have
# arrived while the token was expired: the Telegram poller (which uses the bot
# token, not Claude's) consumed it off Telegram, but Claude's expired token made
# the reply fail, and --continue reloads the transcript without retrying that turn
# or re-fetching the message - so it silently goes unanswered forever. The failed
# message IS in the resumed transcript (with its chat_id), so nudge Barney to
# answer it. Only on --healed, and only once we're at the ready prompt so the
# keystrokes don't land in a consent dialog.
if [ "$HEALED" = 1 ]; then
  pane=$(tmux capture-pane -p -t "$SESSION" 2>/dev/null || true)
  if grep -qE "bypass permissions on|❯ " <<<"$pane"; then
    tmux send-keys -t "$SESSION" -l "[keepalive] You were just re-authenticated after your token briefly expired. Check the end of this conversation: if the most recent Telegram or phone message went unanswered because a turn failed with a login/auth error, answer it now through that same channel (reply with its chat_id). If nothing is unanswered, stay idle and do nothing."
    sleep 1
    tmux send-keys -t "$SESSION" Enter
    echo "[barney] heal restart - nudged Barney to answer any message missed during the auth gap"
  fi
fi

echo "[barney] session started - phone + Telegram both reach it"
echo "[barney] telegram: DM the bot, then run /telegram:access pair <code> in the session"

#!/usr/bin/env python3
"""
barney-cron - persistent, restart-surviving cron for Barney.

WHY THIS EXISTS: Claude Code's built-in CronCreate is session-only - its own spec
says "nothing is written to disk, and the job is gone when Claude exits." Barney's
voice session restarts often (auth refresh/heal), so CronCreate jobs never survive.
This is a real daemon whose jobs live on disk in /workspace/crons/jobs.json, which
persists across session AND container restarts (workspace is a host bind mount).
The daemon is started by entrypoint.sh on every boot.

TWO JOB MODES:
  script - run a shell command each time it's due. If the command prints anything
           to stdout, that text is delivered as a Telegram alert; empty output
           means "all OK" (silent). No LLM involved, so it works even when the
           Claude session is down. Ideal for watchdogs / health checks.
  agent - inject a prompt into the live voice session (tmux) so Barney reasons
           about it and replies through its own channels. Requires the session up
           and idle (skipped if mid-turn, to avoid corrupting an in-flight reply).

CLI (Barney calls this instead of CronCreate for anything that must persist):
  barney-cron add <id> "<cron>" script --command "<sh>" [--telegram <chat_id>]
  barney-cron add <id> "<cron>" agent  --prompt  "<text>"
  barney-cron list
  barney-cron remove <id>
  barney-cron run <id>          # fire once now (test)
  barney-cron daemon            # the scheduler loop (entrypoint runs this)

Cron is standard 5-field local time: "minute hour day-of-month month day-of-week".
"""
import sys, os, json, time, glob, subprocess, fcntl, urllib.request, urllib.parse
from datetime import datetime

CRON_DIR = "/workspace/crons"
JOBS     = os.path.join(CRON_DIR, "jobs.json")
LOG      = os.path.join(CRON_DIR, "cron.log")
TG_ENV   = os.path.expanduser("~/.claude/channels/telegram/.env")
SESSION  = "voice"

def log(msg):
    os.makedirs(CRON_DIR, exist_ok=True)
    # keep the log bounded
    try:
        if os.path.exists(LOG) and os.path.getsize(LOG) > 512_000:
            with open(LOG) as f: tail = f.readlines()[-1000:]
            with open(LOG, "w") as f: f.writelines(tail)
    except Exception:
        pass
    with open(LOG, "a") as f:
        f.write(f"{datetime.now():%F %T} {msg}\n")

def load_jobs():
    os.makedirs(CRON_DIR, exist_ok=True)
    if not os.path.exists(JOBS):
        return []
    try:
        with open(JOBS) as f:
            fcntl.flock(f, fcntl.LOCK_SH)
            try:
                return json.load(f)
            finally:
                fcntl.flock(f, fcntl.LOCK_UN)
    except Exception as e:
        log(f"load_jobs error: {e}")
        return []

def save_jobs(jobs):
    os.makedirs(CRON_DIR, exist_ok=True)
    # exclusive-locked read-modify-write via a lock file, then atomic replace
    lock = open(os.path.join(CRON_DIR, ".jobs.lock"), "w")
    fcntl.flock(lock, fcntl.LOCK_EX)
    try:
        tmp = JOBS + ".tmp"
        with open(tmp, "w") as f:
            json.dump(jobs, f, indent=2)
        os.replace(tmp, JOBS)
    finally:
        fcntl.flock(lock, fcntl.LOCK_UN)
        lock.close()

# ---- cron matching -------------------------------------------------------

def _match_field(val, field):
    if field == "*":
        return True
    for part in field.split(","):
        try:
            if part.startswith("*/"):
                if int(part[2:]) and val % int(part[2:]) == 0:
                    return True
            elif "-" in part:
                a, b = part.split("-");
                if int(a) <= val <= int(b):
                    return True
            elif val == int(part):
                return True
        except ValueError:
            continue
    return False

def cron_due(expr, dt):
    try:
        m, h, dom, mon, dow = expr.split()
    except (ValueError, AttributeError):
        return False
    # cron dow: 0 or 7 = Sunday. python weekday(): Mon=0..Sun=6.
    cdow = (dt.weekday() + 1) % 7            # -> Sun=0, Mon=1 ... Sat=6
    dow_ok = _match_field(cdow, dow) or (cdow == 0 and _match_field(7, dow))
    return (_match_field(dt.minute, m) and _match_field(dt.hour, h)
            and _match_field(dt.day, dom) and _match_field(dt.month, mon) and dow_ok)

# ---- delivery / execution -----------------------------------------------

def tg_send(chat, text):
    try:
        tok = None
        with open(TG_ENV) as f:
            for line in f:
                if line.startswith("TELEGRAM_BOT_TOKEN="):
                    tok = line.strip().split("=", 1)[1]
        if not tok:
            log("tg_send: no TELEGRAM_BOT_TOKEN"); return
        data = urllib.parse.urlencode({"chat_id": chat, "text": text}).encode()
        urllib.request.urlopen(f"https://api.telegram.org/bot{tok}/sendMessage",
                               data=data, timeout=15).read()
    except Exception as e:
        log(f"tg_send error: {e}")

def run_job(job):
    jid, mode = job.get("id", "?"), job.get("mode", "script")
    if mode == "script":
        try:
            r = subprocess.run(["bash", "-lc", job.get("command", "")],
                               capture_output=True, text=True, timeout=300)
            out = (r.stdout or "").strip()
            if out:
                log(f"[{jid}] ALERT: {out[:300]}")
                if job.get("telegram_chat_id"):
                    tg_send(job["telegram_chat_id"], out)
            else:
                log(f"[{jid}] ok (silent)")
        except Exception as e:
            log(f"[{jid}] script error: {e}")
    elif mode == "agent":
        try:
            if subprocess.run(["tmux", "has-session", "-t", SESSION],
                              capture_output=True).returncode != 0:
                log(f"[{jid}] agent skip: no voice session"); return
            pane = subprocess.run(["tmux", "capture-pane", "-p", "-t", SESSION],
                                  capture_output=True, text=True).stdout
            if "esc to interrupt" in pane:
                log(f"[{jid}] agent skip: session busy"); return
            subprocess.run(["tmux", "send-keys", "-t", SESSION, "-l", job.get("prompt", "")])
            time.sleep(0.5)
            subprocess.run(["tmux", "send-keys", "-t", SESSION, "Enter"])
            log(f"[{jid}] agent prompt injected")
        except Exception as e:
            log(f"[{jid}] agent error: {e}")

# ---- telegram relay watchdog --------------------------------------------
#
# The Telegram plugin hands each inbound message to Claude Code as one
# fire-and-forget notification, and channel messages cannot interrupt an
# in-flight turn -- so a message arriving while Barney is mid-turn is dropped
# with no error anywhere, already consumed from Telegram's queue. See
# container/telegram-relay-patch.py, which mirrors every inbound to INBOX.
#
# This reconciles INBOX against the live session transcript and re-injects
# anything that never landed, using the same tmux path as `agent` jobs (the one
# delivery mechanism here that has never failed).

INBOX      = "/workspace/.telegram-inbox.jsonl"
TRANSCRIPT = "/home/node/.claude/projects/-workspace"
GRACE      = 30    # s to let normal delivery win before we consider it lost
MAX_AGE    = 3600  # s after which we stop trying (stale; user has moved on)

# The two Telegram tools. `react` is a read-receipt; `reply` is the only thing
# that actually reaches the user. Barney reacting and then writing his answer as
# terminal text is THE recurring failure of this system -- he experiences it as
# having answered, the user sees an emoji and silence. A CLAUDE.md rule was not
# enough (2026-08-03), so the enforcer below detects it and makes him finish.
TOOL_REPLY = "mcp__plugin_telegram_telegram__reply"
TOOL_REACT = "mcp__plugin_telegram_telegram__react"

def _transcript_tail(limit=400_000):
    """Newest session transcript's tail. Tail-only: these files reach tens of MB
    and only the last few turns can possibly contain a recent message."""
    try:
        files = glob.glob(os.path.join(TRANSCRIPT, "*.jsonl"))
        if not files:
            return ""
        newest = max(files, key=os.path.getmtime)
        size = os.path.getsize(newest)
        with open(newest, "rb") as f:
            if size > limit:
                f.seek(size - limit)
            return f.read().decode("utf-8", "replace")
    except Exception as e:
        log(f"relay: transcript read error: {e}")
        return ""

def _delivered(text, tail):
    """Did this message reach Claude? Compare against the transcript, not the
    screen -- the pane renders dropped messages as if they had arrived."""
    probe = (text or "").strip()[:40]
    if not probe:
        return True                       # nothing to match on; don't re-inject
    # The transcript stores content JSON-encoded, so compare encoded forms.
    # ensure_ascii=False so non-ASCII (curly apostrophes from a phone keyboard,
    # emoji, accents) stay raw UTF-8 -- the Node harness writes the transcript
    # with JS JSON.stringify, which does NOT \uXXXX-escape non-ASCII. Python's
    # default ensure_ascii=True would escape them and never match, so every
    # message with a curly apostrophe in its first 40 chars was falsely judged
    # "never arrived" and re-injected (duplicate-message bug, fixed 2026-08-09).
    return json.dumps(probe, ensure_ascii=False)[1:-1] in tail

def _session_idle():
    try:
        if subprocess.run(["tmux", "has-session", "-t", SESSION],
                          capture_output=True).returncode != 0:
            return False
        pane = subprocess.run(["tmux", "capture-pane", "-p", "-t", SESSION],
                              capture_output=True, text=True).stdout
        return "esc to interrupt" not in pane
    except Exception:
        return False

def _inject(text, chat_id):
    prompt = (
        "[relayed by barney-relay] This Telegram message never reached you -- it "
        "arrived while you were mid-turn and the channel dropped it. Treat it as "
        f"the user's latest message and answer it on Telegram (chat {chat_id}):\n"
        f"{text}"
    )
    _send(prompt)

def _send(prompt):
    subprocess.run(["tmux", "send-keys", "-t", SESSION, "-l", prompt])
    time.sleep(0.5)
    subprocess.run(["tmux", "send-keys", "-t", SESSION, "Enter"])

def _answered(text, tail):
    """Did Barney actually SEND an answer to this message, or only react to it?

    Everything after the message's position in the transcript is this turn's
    work. A `reply` call there means the user got something; only `react` means
    he acknowledged it and then wrote his answer into a terminal nobody reads.
    Returns None when the message can't be located (can't judge -- treat as ok).
    """
    probe = (text or "").strip()[:40]
    if not probe:
        return None
    key = json.dumps(probe, ensure_ascii=False)[1:-1]   # raw UTF-8, see _delivered
    idx = tail.rfind(key)
    if idx == -1:
        return None
    after = tail[idx:]
    if TOOL_REPLY in after:
        return True
    if TOOL_REACT in after:
        return False          # reacted but never replied -- the bug
    return None               # neither yet; turn may still be running

def _nudge(text, chat_id):
    _send(
        "[barney-relay] You reacted to this Telegram message but never called "
        "the reply tool, so the user received an emoji and nothing else -- "
        "whatever you wrote went to a terminal they cannot see. Send your actual "
        f"answer to chat {chat_id} now using the reply tool, with the full "
        "content inside the tool call. The message you owe an answer to:\n"
        f"{text}"
    )

def relay_check(state):
    """One pass. `state` carries the byte offset into INBOX and the pending list
    across calls. Offset starts at EOF so a daemon restart never replays history."""
    if state.get("offset") is None:
        state["offset"] = os.path.getsize(INBOX) if os.path.exists(INBOX) else 0
        state["pending"] = []
        return

    # 1. Drain anything new the plugin has mirrored.
    try:
        if os.path.exists(INBOX):
            size = os.path.getsize(INBOX)
            if size < state["offset"]:        # truncated/rotated
                state["offset"] = 0
            if size > state["offset"]:
                with open(INBOX, "r", encoding="utf-8", errors="replace") as f:
                    f.seek(state["offset"])
                    chunk = f.read()
                    state["offset"] = f.tell()
                for line in chunk.splitlines():
                    line = line.strip()
                    if not line:
                        continue
                    try:
                        state["pending"].append(json.loads(line))
                    except Exception:
                        pass
    except Exception as e:
        log(f"relay: inbox read error: {e}")
        return

    if not state["pending"]:
        return

    # 2. Anything past the grace period gets reconciled against the transcript.
    #    Two distinct failures are handled here:
    #      a) the message never reached Claude at all      -> re-inject it
    #      b) it reached him, he reacted, but never replied -> make him answer
    now, tail, keep = time.time(), None, []
    for msg in state["pending"]:
        age = now - (msg.get("ts", 0) / 1000)
        text, chat = msg.get("text", ""), msg.get("chat_id", "")
        if age < GRACE:
            keep.append(msg); continue
        if age > MAX_AGE:
            log(f"relay: giving up on message aged {int(age)}s"); continue
        if tail is None:
            tail = _transcript_tail()

        if not _delivered(text, tail):
            # (a) never arrived
            if not _session_idle():
                keep.append(msg); continue
            try:
                _inject(text, chat)
                log(f"relay: RE-INJECTED dropped message ({int(age)}s old)")
            except Exception as e:
                log(f"relay: inject failed: {e}"); keep.append(msg)
            continue

        # (b) arrived -- did an answer actually leave the box? Only judge once
        # the turn is over; mid-turn he may still be composing the reply.
        if not _session_idle():
            keep.append(msg); continue
        answered = _answered(text, tail)
        if answered is True or answered is None:
            continue                       # replied, or can't tell -- leave it
        if msg.get("nudged"):
            log("relay: still unanswered after nudge; giving up"); continue
        try:
            _nudge(text, chat)
            msg["nudged"] = True
            keep.append(msg)               # re-check that he complied
            log(f"relay: NUDGED - reacted without replying ({int(age)}s old)")
        except Exception as e:
            log(f"relay: nudge failed: {e}"); keep.append(msg)
    state["pending"] = keep[-50:]           # bound it; never grow unwatched

# ---- daemon --------------------------------------------------------------

def daemon():
    log("barney-cron daemon started")
    fired = {}   # id -> "YYYY-MM-DD HH:MM" (prevents double-fire within a minute)
    relay = {}   # offset + pending list for the telegram relay watchdog
    while True:
        now = datetime.now()
        stamp = now.strftime("%F %H:%M")
        for job in load_jobs():
            if not job.get("enabled", True):
                continue
            jid = job.get("id")
            if fired.get(jid) == stamp:
                continue
            if cron_due(job.get("cron", ""), now):
                fired[jid] = stamp
                run_job(job)
        try:
            relay_check(relay)
        except Exception as e:
            log(f"relay: unexpected error: {e}")   # never kill the cron loop
        time.sleep(10)

# ---- CLI -----------------------------------------------------------------

def _get_opt(args, name, default=None):
    return args[args.index(name) + 1] if name in args and args.index(name) + 1 < len(args) else default

def main():
    a = sys.argv[1:]
    if not a:
        print(__doc__); return
    cmd = a[0]
    if cmd == "daemon":
        daemon()
    elif cmd == "add":
        # add <id> "<cron>" <mode> [--command X|--prompt X] [--telegram chat]
        jid, expr, mode = a[1], a[2], a[3]
        job = {"id": jid, "cron": expr, "mode": mode, "enabled": True}
        if mode == "script":
            job["command"] = _get_opt(a, "--command", "")
            if _get_opt(a, "--telegram"):
                job["telegram_chat_id"] = _get_opt(a, "--telegram")
        elif mode == "agent":
            job["prompt"] = _get_opt(a, "--prompt", "")
        jobs = [j for j in load_jobs() if j.get("id") != jid]
        jobs.append(job)
        save_jobs(jobs)
        print(f"added cron '{jid}': {expr} ({mode}) - persists across restarts")
    elif cmd == "list":
        jobs = load_jobs()
        if not jobs:
            print("(no persistent crons)"); return
        for j in jobs:
            tail = j.get("command") or j.get("prompt") or ""
            print(f"{j['id']:>10}  {j.get('cron'):<16} {j.get('mode'):<7} "
                  f"{'on ' if j.get('enabled',True) else 'OFF'} {tail[:60]}")
    elif cmd == "remove":
        jobs = [j for j in load_jobs() if j.get("id") != a[1]]
        save_jobs(jobs)
        print(f"removed cron '{a[1]}'")
    elif cmd == "run":
        for j in load_jobs():
            if j.get("id") == a[1]:
                run_job(j); print(f"ran '{a[1]}' once (see {LOG})"); return
        print(f"no cron '{a[1]}'")
    else:
        print(f"unknown command: {cmd}\n{__doc__}")

if __name__ == "__main__":
    main()

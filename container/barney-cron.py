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
import sys, os, json, time, subprocess, fcntl, urllib.request, urllib.parse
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

# ---- daemon --------------------------------------------------------------

def daemon():
    log("barney-cron daemon started")
    fired = {}   # id -> "YYYY-MM-DD HH:MM" (prevents double-fire within a minute)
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
        time.sleep(20)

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

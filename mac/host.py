#!/usr/bin/env python3
"""Prepare and open the dedicated native Claude Code project."""
from __future__ import annotations

import argparse
import json
import os
import re
import shlex
import shutil
import signal
import subprocess
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path

SOURCE = Path(__file__).resolve().parent
HOME = Path.home() / ".barney/mac-bridge"
SHARED = SOURCE.parent / "workspace/.mac-helper"
SESSION = "barney-mac"
# Claude Code asks this on every launch with --dangerously-load-development-channels.
# The supervisor answers it so the worker comes back after a restart. It answers
# nothing else: folder trust, tool permissions and macOS prompts still wait.
# The text is from Claude Code 2.1.319. If an update changes it, the worker
# stops at needs_local_input until this pattern is updated. Whitespace may be
# a line break, for a narrow pane. No other selection cursor may come between.
CHANNEL_WARNING = re.compile(
    r"Loading\s+development\s+channels(?:(?!❯).)*"
    r"❯\s*1\.\s*I\s+am\s+using\s+this\s+for\s+local\s+development\s*\n\s*2\.\s*Exit", re.S)

# Computer Use asks before it controls an app, and forgets the answer when the
# worker restarts. The supervisor allows it only when SketchUp is the one app
# asked for, so SketchUp tasks never wait on the Mac screen. Every other app
# still waits for the user.
APP_PROMPT = "Computer Use wants to control these apps"
APP_LINE = re.compile(r"^\s*[◉◯]\s+(\S.*?)\s*$", re.M)
ALLOWED_APPS = ["SketchUp"]
ALLOW_OPTION = re.compile(r"❯\s*Allow for this session \(1 app\)")

# Limits in seconds. docs/mac-helper.md gives the reasons.
BLOCKED_AFTER = 60       # No progress for this long: report the job as blocked.
BLOCK_LIMIT = 30 * 60    # No reply and no new screen for this long: end the job.
REPLY_LIMIT = 60 * 60    # The screen moves but no reply came for this long: end the job.
JOB_LIMIT = 12 * 3600    # No job runs longer than this.
START_LIMIT = 5 * 60     # A worker that is not ready for this long is restarted.
RESTART_CAP = 6 * 3600   # The wait doubles after each such restart, up to this.

# Why work stopped, and what the user must do. The supervisor never answers
# these screens. Plain text only: notify_user puts the first part in AppleScript.
REASONS = {
    "permission_prompt": ("Claude Code waits at a prompt on the Mac screen.",
                          "Answer it on the Mac: run ./mac/host.sh there. Barney cannot answer this prompt."),
    "permission_request": ("Claude Code waits for a permission decision.",
                           "Answer the permission request in the Telegram topic."),
    "login_expired": ("The Claude Code login on the Mac has expired.",
                      "The supervisor restarts the worker to load the current login. "
                      "If the status still shows login_expired, run ./mac/host.sh on the Mac and enter /login."),
    "usage_limit": ("Claude Code reached its usage limit.",
                    "Wait for the reset time on the screen. Then send the task again."),
    "no_progress": ("The Mac session shows no progress: no reply and no new screen.",
                    "Run ./mac/host.sh on the Mac and inspect the session."),
    "no_reply": ("The Mac session is active but sent no reply for a long time.",
                 "Run ./mac/host.sh on the Mac and inspect the session."),
    "job_limit": ("The task ran longer than the limit for one task.",
                  "Send the remaining work as a new, smaller task."),
    "not_ready": ("The Mac session has not started.",
                  "Run ./mac/host.sh on the Mac and inspect startup or permission prompts."),
}
# Known screens. They only select the reason and the advice: a still screen
# that matches nothing is blocked too. The first match wins. A prompt is the
# lowest thing on the screen, so it comes before text that can be old. The
# last two end a job early, so they match exact messages in the last lines only.
SCREENS = (
    ("permission_prompt", 30, re.compile(r"Enter to confirm|Do you want|wants to (?:use|control)|❯\s*(?:\d+\.\s*)?(?:Yes|No|Allow|Deny)\b")),
    ("login_expired", 12, re.compile(r"login expired|run /login|not logged in", re.I)),
    ("usage_limit", 12, re.compile(r"usage limit reached|hit your (?:\w+ )?limit", re.I)),
)


def call(shared, port, path, body=None):
    request = urllib.request.Request(f"http://127.0.0.1:{port}{path}",
        data=json.dumps(body).encode() if body is not None else None,
        headers={"Authorization": "Bearer " + (shared / "token").read_text().strip(), "Content-Type": "application/json"})
    with urllib.request.build_opener(urllib.request.ProxyHandler({})).open(request, timeout=3) as response:
        return json.load(response)


def status(shared=SHARED, port=9879):
    return call(shared, port, "/status")


def prepare(home=HOME, shared=SHARED, port=9879):
    import secrets
    project = home / "project"
    for folder in (home, project, shared, shared / "files"):
        folder.mkdir(parents=True, exist_ok=True, mode=0o700)
    token = shared / "token"
    if not token.exists():
        token.write_text(secrets.token_urlsafe(32))
        token.chmod(0o600)
    shutil.copy2(SOURCE / "project/CLAUDE.md", project / "CLAUDE.md")
    config = {"mcpServers": {"barney": {"command": sys.executable, "args": [
        str(SOURCE / "channel.py"), "--home", str(home), "--shared", str(shared), "--port", str(port)]}}}
    (project / ".mcp.json").write_text(json.dumps(config, indent=2) + "\n")
    (project / ".mcp.json").chmod(0o600)
    command = home / "Open Barney Mac.command"
    command.write_text("#!/bin/sh\nexec " + shlex.join([sys.executable, str(SOURCE / "host.py"),
        "attach", "--home", str(home), "--shared", str(shared), "--port", str(port)]) + "\n")
    command.chmod(0o700)
    return project


def command(project, claude):
    resume = ["--continue"] if (project / ".session-started").exists() else []
    return [claude, *resume, "--name", "Barney Mac", "--permission-mode", "auto",
        "--dangerously-load-development-channels", "server:barney",
        "--allowedTools", "mcp__barney__ready", "mcp__barney__reply",
        "--disallowedTools", "AskUserQuestion", "EnterPlanMode", "ExitPlanMode",
        "--", "Read this project's CLAUDE.md. Call the barney channel ready tool, then wait for requests. "
              "Every request from before this start has ended: never continue, repeat or answer it. "
              "Do not inspect other files or operate apps until a new request arrives."]


def pane_pid(tmux):
    """The worker's process: the session runs host.py start, which becomes claude."""
    out = subprocess.run([tmux, "display-message", "-p", "-t", SESSION, "#{pane_pid}"],
                         capture_output=True, text=True).stdout.strip()
    return int(out) if out.isdigit() else None


def end_process(pid, wait=10):
    """SIGTERM, then SIGKILL if it is still running after `wait` seconds."""
    for sig in (signal.SIGTERM, signal.SIGKILL):
        try:
            os.kill(pid, sig)
        except ProcessLookupError:
            return
        for _ in range(int(wait * 2)):
            time.sleep(0.5)
            try:
                os.kill(pid, 0)
            except ProcessLookupError:
                return


def is_claude(pid):
    name = subprocess.run(["ps", "-o", "comm=", "-p", str(pid)], capture_output=True, text=True).stdout.strip()
    return Path(name).name == "claude"


def end_orphan(shared, port):
    """A worker that outlived its tmux session keeps the port, so a new one cannot start.

    Claude Code survives the hangup when its session is killed. End it unless it is
    working on a request. Raises so the supervisor reports it instead of "running".
    """
    try:
        state = status(shared, port)
    except (OSError, ValueError):
        return
    parent = state.get("ppid")
    # Its screen cannot be read. A busy one keeps its job until it is silent for too long.
    busy = state.get("busy") and (state.get("idle_seconds") or 0) < REPLY_LIMIT
    if busy or not isinstance(parent, int) or not is_claude(parent):
        raise RuntimeError("A worker without a tmux session still holds the port.")
    if state.get("busy"):
        fail_job(shared, port, state.get("current_job"), "no_reply")
    end_process(parent)
    raise RuntimeError("Ended a worker that had no tmux session.")


def ensure_session(home, shared, port):
    tmux = shutil.which("tmux")
    if not tmux:
        raise RuntimeError("tmux is required to keep the Mac session alive after closing Terminal.")
    if subprocess.run([tmux, "has-session", "-t", SESSION], capture_output=True).returncode:
        end_orphan(shared, port)
        launch = shlex.join([sys.executable, str(SOURCE / "host.py"), "start",
                            "--home", str(home), "--shared", str(shared), "--port", str(port)])
        # A fixed size, so the startup warning does not wrap in a narrow phone pane.
        subprocess.run([tmux, "new-session", "-d", "-s", SESSION, "-x", "120", "-y", "40",
                        "-c", str(home / "project"), launch], check=True)
    return tmux


def capture(tmux):
    return subprocess.run([tmux, "capture-pane", "-p", "-t", SESSION], capture_output=True, text=True, timeout=10).stdout


def read_screen(pane):
    """Classify the pane locally. Terminal output must stay out of shared status files."""
    lines = [line.rstrip() for line in pane.splitlines() if line.strip()]
    reason = next((reason for reason, last, pattern in SCREENS if pattern.search("\n".join(lines[-last:]))), None)
    return reason


class Watch:
    """Find a job that makes no progress. Progress is a reply, or a screen not seen before.

    A changed screen alone proves nothing: a waiting prompt blinks between the
    same frames. Working Claude Code shows a running timer, so each frame is new.
    """

    def __init__(self):
        self.job, self.frames, self.moved = None, set(), 0.0

    def check(self, state, pane, now):
        """None while the job progresses. Otherwise the reason, and whether to end the job."""
        job = state.get("current_job")
        if job != self.job:
            self.job, self.frames, self.moved = job, set(), now
        if not job:
            return None
        if hash(pane) not in self.frames:
            self.frames.add(hash(pane))
            self.moved = now
        replied = state.get("last_activity") or now
        progress = max(self.moved, replied)
        still = now - progress
        reason = read_screen(pane)
        if state.get("current_state") == "needs_approval":
            reason = "permission_request"
        if now - (state.get("current_created") or now) >= JOB_LIMIT:
            reason, end = "job_limit", True
        elif now - replied >= REPLY_LIMIT:
            reason, end = "no_reply", True
        elif still < BLOCKED_AFTER:
            return None
        else:
            reason = reason or "no_progress"
            # No approval can repair these two, so the job does not wait.
            end = still >= BLOCK_LIMIT or reason in ("login_expired", "usage_limit")
        detail, action = REASONS[reason]
        return {"job_id": job, "reason": reason, "detail": detail, "action": action,
                "since": progress, "ends_at": progress + BLOCK_LIMIT, "end": end}


def fail_job(shared, port, job, reason):
    """Record the job as failed. It is never run again."""
    detail, action = REASONS[reason]
    summary = (f"The Mac supervisor ended this task. Reason: {detail} The task may be partly done. "
               "It is not run again automatically. Check the result on the Mac before you send it again. "
               f"The advice while it waited: {action}")
    try:
        call(shared, port, "/fail", {"job_id": job, "reason": reason, "summary": summary})
    except (OSError, ValueError):
        pass  # A channel that does not answer fails the job itself when it starts again.


def end_job(shared, port, job, reason):
    """Fail the job, then end the worker: it cannot continue the task, and its
    prompt goes away without any key. The supervisor starts a new worker."""
    fail_job(shared, port, job, reason)
    stop_worker()


def notify_user(text):
    """Show a macOS notification. The text is a fixed sentence, never screen or task text."""
    try:
        subprocess.run(["/usr/bin/osascript", "-e", f'display notification "{text}" with title "Barney Mac helper"'],
                       capture_output=True, timeout=10)
    except (OSError, subprocess.SubprocessError):
        pass


def app_prompt_apps(pane):
    """The apps a Computer Use prompt on screen asks for, or None."""
    if APP_PROMPT not in pane:
        return None
    # Only the screen below the last prompt counts: the startup message above
    # it also starts with "❯".
    block = pane[pane.rindex(APP_PROMPT):]
    if block.count("❯") != 1:
        return None
    return APP_LINE.findall(block[:block.index("❯")])


def allow_sketchup(tmux):
    """Allow a Computer Use prompt that asks for SketchUp alone. Returns whether it did."""
    if app_prompt_apps(capture(tmux)) != ALLOWED_APPS:
        return False
    pane = capture(tmux)
    if not ALLOW_OPTION.search(pane[pane.rindex(APP_PROMPT):]):
        subprocess.run([tmux, "send-keys", "-t", SESSION, "Down"], check=True)
        time.sleep(0.5)
        pane = capture(tmux)
    # Check again after the move: Enter goes only to the SketchUp prompt's Allow.
    if app_prompt_apps(pane) != ALLOWED_APPS or not ALLOW_OPTION.search(pane[pane.rindex(APP_PROMPT):]):
        return False
    subprocess.run([tmux, "send-keys", "-t", SESSION, "Enter"], check=True)
    return True


def confirm_channel_warning(tmux, answered=None):
    """Accept the development channel warning if the session is showing it.

    Answers once per worker process, so a slow start never gets a second Enter
    that would land on the next prompt. Returns the process answered, or None.
    """
    pane = capture(tmux)
    if pane.count("❯") != 1 or not CHANNEL_WARNING.search(pane):
        return None
    pid = pane_pid(tmux)
    if pid is None or pid == answered:
        return None
    subprocess.run([tmux, "send-keys", "-t", SESSION, "Enter"], check=True)
    return pid


def stop_worker():
    """End the worker process, then its tmux session."""
    tmux = shutil.which("tmux") or "tmux"
    pid = pane_pid(tmux)
    if pid:
        end_process(pid)
    subprocess.run([tmux, "kill-session", "-t", SESSION], capture_output=True)


def supervise(home, shared, port):
    """Keep the terminal alive. Accept the development channel warning, and
    allow Computer Use to control SketchUp during a task. Report a blocked job,
    end one that stays blocked, and restart a worker that does not become ready."""
    started = time.monotonic()
    answered = None
    allowed_at = -60.0
    watch, told, ended, restarts = Watch(), None, None, 0
    while True:
        report = {"time": time.time(), "session": SESSION}
        if ended:
            report["ended"] = ended
        if (home / "SUSPENDED").exists():
            report["state"] = "stopped"
        else:
            tmux = None
            try:
                tmux = ensure_session(home, shared, port)
                try:
                    state = status(shared, port)
                except (OSError, ValueError) as exc:
                    state = {}
                    report["error"] = type(exc).__name__
                ready = state.get("ready")
                report["state"] = "running" if ready else "starting"
                if ready:
                    started, restarts = time.monotonic(), 0
                    (home / "project/.session-started").touch(mode=0o600)
                    # The pause lets one answer land before the screen is read again.
                    if state.get("busy") and time.monotonic() - allowed_at > 15 and allow_sketchup(tmux):
                        allowed_at = time.monotonic()
                        report["allowed"] = "SketchUp"
                    blocked = watch.check(state, capture(tmux) if state.get("current_job") else "", report["time"])
                    if blocked:
                        end = blocked.pop("end")
                        report.update(blocked, state="blocked")
                        if told != (blocked["job_id"], blocked["reason"]):
                            told = (blocked["job_id"], blocked["reason"])
                            notify_user(blocked["detail"])
                        if end:
                            end_job(shared, port, blocked["job_id"], blocked["reason"])
                            ended = {key: blocked[key] for key in ("job_id", "reason", "detail", "action")} | {"time": report["time"]}
                            report.update(state="starting", ended=ended)
                            started = time.monotonic()
                elif pid := confirm_channel_warning(tmux, answered):
                    answered = pid
                    report["confirmed"] = "development channels"
            except (OSError, ValueError, RuntimeError, subprocess.SubprocessError) as exc:
                report.update(state="starting", error=type(exc).__name__)
            waited = time.monotonic() - started
            if report["state"] == "starting" and waited > 60:
                try:
                    reason = read_screen(capture(tmux)) if tmux else None
                except (OSError, subprocess.SubprocessError):
                    reason = None
                reason = reason or "not_ready"
                report.update(state="needs_local_input", reason=reason, detail=REASONS[reason][0], action=REASONS[reason][1],
                              error="Native session is not ready. Open mac/host.sh to inspect startup or permission prompts.")
                # A new worker loads the current login and clears a dead channel.
                # The wait doubles, so a worker that cannot start is not restarted in a loop.
                # A prompt is the same after a restart, so it waits for the user. A usage
                # limit ends by itself, but the session may not continue after it.
                if reason in ("login_expired", "not_ready", "usage_limit") and waited > min(START_LIMIT * 2 ** restarts, RESTART_CAP):
                    restarts += 1
                    started = time.monotonic()
                    report["restarted"] = restarts
                    try:
                        stop_worker()
                    except OSError:
                        pass
        try:
            temp = shared / "host-status.tmp"
            temp.write_text(json.dumps(report))
            temp.chmod(0o600)
            temp.replace(shared / "host-status.json")
        except OSError:
            pass  # The next pass writes it. The supervisor must not stop.
        time.sleep(5)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("command", choices=["prepare", "start", "open", "attach", "supervise", "status", "resume", "stop"])
    parser.add_argument("--home", type=Path, default=HOME)
    parser.add_argument("--shared", type=Path, default=SHARED)
    parser.add_argument("--port", type=int, default=9879)
    args = parser.parse_args()
    if args.command == "status":
        print(json.dumps(status(args.shared, args.port), indent=2))
        return
    if args.command == "resume":
        (args.home / "PAUSED").unlink(missing_ok=True)
        (args.home / "SUSPENDED").unlink(missing_ok=True)
        print("Mac session supervision and new requests resumed.")
        return
    if args.command == "stop":
        args.home.mkdir(parents=True, exist_ok=True)
        (args.home / "SUSPENDED").touch(mode=0o600)
        (args.home / "PAUSED").touch(mode=0o600)
        stop_worker()
        print("Stopped the dedicated Mac session. Use mac/host.sh resume before starting it again.")
        return
    project = prepare(args.home, args.shared, args.port)
    if args.command == "prepare":
        print("Prepared native Claude Code project:", project)
        return
    if args.command == "supervise":
        supervise(args.home, args.shared, args.port)
        return
    if args.command == "attach":
        tmux = ensure_session(args.home, args.shared, args.port)
        os.execv(tmux, [tmux, "attach-session", "-t", SESSION])
    if args.command == "open":
        ensure_session(args.home, args.shared, args.port)
        subprocess.run(["/usr/bin/open", "-a", "Terminal", str(args.home / "Open Barney Mac.command")], check=True)
        return
    try:
        existing = status(args.shared, args.port)
    except urllib.error.HTTPError:
        raise SystemExit("The existing service rejected authentication. Check its token before starting a new session.") from None
    except (OSError, ValueError):
        existing = None
    if existing:
        raise SystemExit("A service already uses this port. Check mac/host.sh status before starting another session.")
    claude = shutil.which("claude") or str(Path.home() / ".local/bin/claude")
    os.chdir(project)
    os.execv(claude, command(project, claude))


if __name__ == "__main__":
    main()

#!/usr/bin/env python3
"""PreToolUse hook: keep slow work out of the main session's foreground.

CLAUDE.md already tells Barney to delegate long work and to background anything
slow. That is context, not enforcement, and it gets ignored. On 2026-08-11 the
main session ran a full PHP suite in the foreground for 7 minutes while two
Telegram messages sat queued: a blocked turn cannot read the channel, so the user
saw silence and assumed Barney was stuck. This hook makes the rule mechanical.

It denies a Bash call in the MAIN session when the command is known-slow and is
not backgrounded. The denial reason tells Claude exactly how to proceed, so it
retries correctly rather than just failing.

Subagents are exempt on purpose. Running the suite in a throwaway context is the
behaviour we want, and blocking it would break delegation itself. The hook input
carries `agent_id` only for subagent calls, so its presence is the discriminator.

Fail open, always. A hook that errors must never wedge Barney, so every failure
path returns no decision and lets the normal permission flow run.
"""
import json
import os
import re
import sys
import time

# Commands worth a denial: test suites, builds, installs, image builds, and
# long-lived dev servers. Matched against the whole command string, so a pipeline
# like `docker compose exec -T app php artisan test | grep Tests:` still trips.
# Keep these specific. A bare "test" or "build" would catch far too much.
SLOW = [
    r"\bartisan\s+test\b",
    r"\b(phpunit|pest)\b",
    r"\bnpm\s+(test|ci|install)\b",
    r"\bnpm\s+run\s+(build|dev|test|e2e)\b",
    r"\b(yarn|pnpm)\s+(test|install|build|dev)\b",
    r"\b(vitest|jest|playwright|cypress)\b",
    r"\bcomposer\s+(install|update)\b",
    r"\bdocker(\s+compose)?\s+build\b",
    r"\bdocker\s+compose\s+up\b",
    r"\bpytest\b",
    r"\bgo\s+test\b",
    r"\bcargo\s+(test|build)\b",
    r"\bmvn\s+(test|package|install)\b",
    r"\b(gradle|\./gradlew)\s+(test|build)\b",
]

LOG = os.path.expanduser("~/.barney/foreground-guard.log")

REASON = (
    "Blocked: `{cmd}` is long-running, and you are the MAIN session. A foreground "
    "tool call blocks your whole turn, so voice and Telegram messages queue "
    "unanswered and the user sees silence (this cost the user 7 minutes of it on "
    "2026-08-11). Do one of these instead:\n"
    "  1. Delegate it to a subagent. Subagents are exempt from this hook, and this "
    "is the preferred route for anything substantive (see CLAUDE.md, 'You are an "
    "orchestrator').\n"
    "  2. If you must run it yourself, re-send this exact call with "
    "`run_in_background: true`, then end your turn so you go idle.\n"
    "Do not try to evade this by rewording the command."
)


def log(agent_id, tool, decision, command):
    """Append one audit line. Never raises: logging must not break the hook."""
    try:
        os.makedirs(os.path.dirname(LOG), exist_ok=True)
        where = "subagent" if agent_id else "main"
        with open(LOG, "a") as fh:
            fh.write("%s %-8s %-6s %-5s %s\n" % (
                time.strftime("%F %T"), where, tool, decision, command[:120]))
    except Exception:
        pass


def allow():
    """No decision: fall through to the normal permission flow."""
    sys.exit(0)


def main() -> None:
    try:
        payload = json.load(sys.stdin)
    except Exception:
        allow()

    tool = payload.get("tool_name", "")
    if tool != "Bash":
        allow()

    # `agent_id` is present ONLY inside a subagent. Subagents do the slow work;
    # that is the whole point of delegating, so let them straight through.
    if payload.get("agent_id"):
        allow()

    tool_input = payload.get("tool_input") or {}
    command = str(tool_input.get("command", ""))

    # Already backgrounded: the turn stays responsive, which is all we wanted.
    if tool_input.get("run_in_background") is True:
        log(None, tool, "bg", command)
        allow()

    if not any(re.search(p, command) for p in SLOW):
        allow()

    log(None, tool, "DENY", command)
    print(json.dumps({
        "hookSpecificOutput": {
            "hookEventName": "PreToolUse",
            "permissionDecision": "deny",
            "permissionDecisionReason": REASON.format(cmd=command[:160]),
        }
    }))
    sys.exit(0)


if __name__ == "__main__":
    try:
        main()
    except SystemExit:
        raise
    except Exception:
        allow()   # fail open: never wedge Barney over a hook bug

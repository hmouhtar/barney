#!/usr/bin/env python3
"""PostToolUse hook: tell the phone what Barney just did.

While Claude is deep in a long task it cannot speak (speaking is a tool call,
and it's busy making other ones). This hook fires after every tool use and
POSTs a one-line summary to barney-channel's /progress endpoint, which
throttles and speaks it. Fire-and-forget: a dead channel server must never
slow down or fail the actual work.
"""
import json
import os
import sys
import urllib.request


def main() -> None:
    token = os.environ.get("BARNEY_TOKEN")
    if not token:
        return

    try:
        payload = json.load(sys.stdin)
    except json.JSONDecodeError:
        return

    tool = payload.get("tool_name", "")

    # Report only meaningful, low-frequency actions. Read/search tools fire in
    # bursts -- a single research subagent makes dozens of WebFetch/WebSearch
    # calls -- and reporting each one floods the phone with "WebFetch" noise.
    # Barney narrates the substance himself now via `say`; this hook is just a
    # backstop for the actions worth seeing.
    NOISY = {
        "WebFetch", "WebSearch", "Read", "Grep", "Glob", "LS",
        "ToolSearch", "TodoWrite", "NotebookRead", "BashOutput",
    }
    if tool in ("", *NOISY) or tool.startswith("mcp__barney"):
        return

    inp = payload.get("tool_input", {}) or {}
    if tool in ("Task", "Agent"):
        # A subagent starting is worth one line; its internal tools are not.
        line = "dispatched a subtask"
    else:
        detail = (
            inp.get("description")
            or inp.get("file_path")
            or (inp.get("command", "")[:60])
            or ""
        )
        line = f"{tool}: {detail}" if detail else tool

    req = urllib.request.Request(
        f"http://localhost:{os.environ.get('BARNEY_CHANNEL_PORT', '8790')}"
        f"/progress?token={token}",
        data=line.encode(),
        method="POST",
    )
    try:
        urllib.request.urlopen(req, timeout=2)
    except OSError:
        pass


if __name__ == "__main__":
    try:
        main()
    except Exception:
        pass
    sys.exit(0)

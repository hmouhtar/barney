#!/usr/bin/env python3
"""Stop hook: tell the phone Claude went idle.

Fires when Claude finishes a turn and stops. The phone's status bar can see a
task START (an utterance goes in, tool pings arrive) but has no way to know it
ENDED -- so without this it would sit on "working…" forever after the last tool.
This flips it back to idle. Fire-and-forget: a dead channel server must never
slow down or fail Claude stopping.
"""
import os
import sys
import urllib.request


def main() -> None:
    token = os.environ.get("BARNEY_TOKEN")
    if not token:
        return
    port = os.environ.get("BARNEY_CHANNEL_PORT", "8790")
    req = urllib.request.Request(
        f"http://localhost:{port}/status?token={token}&state=idle",
        data=b"",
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

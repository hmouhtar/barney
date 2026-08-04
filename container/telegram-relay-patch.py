#!/usr/bin/env python3
"""
telegram-relay-patch - make inbound Telegram messages recoverable.

THE BUG THIS WORKS AROUND (diagnosed 2026-08-02, plugin v0.0.6, latest available):
the official Telegram channel plugin hands each inbound message to Claude Code as
a single fire-and-forget MCP notification. Channel messages cannot interrupt an
in-flight turn, so a message that arrives while Barney is mid-turn is discarded
by the Claude Code side. The plugin never learns this (its only error path is a
transport failure), nothing is logged, and the message is already consumed from
Telegram's queue -- so it is gone. Symptom: Barney reacts to a message on
Telegram but never answers it, and his terminal renders the text as though it
had been delivered while his input buffer is actually empty.

THE FIX: mirror every inbound message to /workspace/.telegram-inbox.jsonl at the
moment the plugin fires the notification. barney-cron's relay watchdog then
reconciles that file against the session transcript and re-injects, via tmux,
anything that never arrived. This file only does the mirroring half.

Idempotent: re-running is a no-op once the marker is present. entrypoint.sh runs
it on every boot because the plugin cache is refetched on plugin updates, which
silently reverts the patch -- and a reverted patch fails silently (messages just
start disappearing again), so this must not be a one-time manual step.

Exit codes: 0 = patched or already patched (or plugin absent -- not fatal,
Barney may be running without the Telegram channel), 1 = anchor not found, which
means the upstream file changed and the patch needs re-deriving.
"""
import glob
import sys

MARKER = "[barney-relay]"
INBOX = "/workspace/.telegram-inbox.jsonl"

# Anchored on the comment block immediately above the inbound delivery, not on
# `mcp.notification({` alone -- the file has three such calls and the other two
# are permission-request events.
ANCHOR = "  // image_path goes in meta only"

PATCH = f"""  // {MARKER} Mirror inbound to disk before handing it to Claude Code. The
  // notification below is fire-and-forget and channel messages cannot interrupt
  // an in-flight turn, so a message arriving mid-turn is dropped with no error
  // anywhere. barney-cron's relay watchdog reconciles this file against the
  // session transcript and re-injects the losses. writeFileSync + flag 'a' is
  // used because it is already imported here; do not add an import.
  try {{
    writeFileSync(
      '{INBOX}',
      JSON.stringify({{ ts: Date.now(), chat_id: String(chat_id), text }}) + '\\n',
      {{ flag: 'a', mode: 0o600 }},
    )
  }} catch {{}}

"""


def main() -> int:
    targets = glob.glob(
        "/home/node/.claude/plugins/cache/*/telegram/*/server.ts"
    )
    if not targets:
        print("[relay-patch] telegram plugin not installed - nothing to do")
        return 0

    rc = 0
    for path in targets:
        src = open(path, encoding="utf-8").read()

        if MARKER in src:
            print(f"[relay-patch] already patched: {path}")
            continue

        idx = src.find(ANCHOR)
        if idx == -1:
            print(f"[relay-patch] ERROR anchor not found, plugin changed: {path}")
            rc = 1
            continue

        patched = src[:idx] + PATCH + src[idx:]
        open(path, "w", encoding="utf-8").write(patched)
        print(f"[relay-patch] patched: {path}")

    return rc


if __name__ == "__main__":
    sys.exit(main())

# Channel reliability

Barney is only useful if a message you send actually reaches him and his answer
actually reaches you. Both halves have failed in practice, silently, in ways that
look identical to "he's ignoring me". This documents each failure, the machinery
that works around it, and — importantly — how to tell them apart when it happens
again.

The theme running through all of it: **every one of these fails silently.** No
error, no log, no crash. The session looks healthy the whole time. So the
diagnostics matter as much as the fixes.

---

## 1. Inbound messages dropped mid-turn

**The bug** (diagnosed 2026-08-02, Telegram plugin v0.0.6)

The official Telegram channel plugin hands each inbound message to Claude Code as
a single fire-and-forget MCP notification. Channel messages cannot interrupt an
in-flight turn, so a message that arrives while Barney is mid-turn is discarded by
the Claude Code side. The plugin never learns — its only error path is a transport
failure. Nothing is logged, and the message is already consumed from Telegram's
queue, so it is simply gone.

The symptom is maddening: Barney reacts to your message but never answers it, and
his terminal renders the text as though it had been delivered while his input
buffer is actually empty.

**The workaround — two halves**

`container/telegram-relay-patch.py` patches the plugin's `server.ts` to mirror
every inbound message to `/workspace/.telegram-inbox.jsonl` *before* handing it to
Claude Code. That's the only half that has to happen inline.

The relay watchdog in `container/barney-cron.py` then reconciles that inbox
against the live session transcript and re-injects, via tmux, anything that never
landed. tmux `send-keys` is used deliberately: it is the one delivery path in this
system that has never failed.

**Why the patch re-applies on every boot**

`entrypoint.sh` runs the patch script on every start, and this is not optional.
The plugin cache is refetched on plugin updates, which silently reverts the patch
— and a reverted patch fails silently, meaning messages just quietly start
disappearing again. It's idempotent (marker-guarded), so re-running costs nothing.

It exits `1` if its anchor comment is missing, which means upstream changed the
file and the patch needs re-deriving. **Watch for that line at boot** — it's the
difference between "protected" and "silently unprotected".

---

## 2. Reacted but never replied

**The bug**

This one is Barney's own failure mode, not the plugin's, and it is the single most
damaging one in the system. He reacts to a Telegram message as a read receipt,
then writes his actual answer as ordinary terminal text and never calls the
`reply` tool. He experiences that as having answered. You see an emoji and
silence, assume he's broken, and the answer he worked on is lost — it exists only
on a screen nobody is looking at.

Recorded occurrences: 2026-07-31, 2026-08-03. Each cost hours of apparent silence.

**Why a rule wasn't enough**

`config/CLAUDE.md` has an explicit section on this ("A reaction is NOT an answer").
It still happened again, so the watchdog now enforces it mechanically.

**The enforcement**

After a message is confirmed delivered and the turn is over, the watchdog looks at
everything in the transcript after that message's position:

| Found after the message | Meaning | Action |
|---|---|---|
| `…telegram__reply` | You got something | Nothing |
| `…telegram__react` only | Reacted, never answered — the bug | Nudge |
| Neither | Turn may still be running | Wait |

The nudge tells him plainly that the user received an emoji and nothing else, and
to resend with the full content *inside* the tool call. He gets one nudge; if he
still doesn't comply, the watchdog logs and gives up rather than looping.

---

## 3. The Telegram MCP server not starting at all

**The bug** (2026-08-04)

When the session autostarts from `entrypoint.sh` during container boot, the
Telegram plugin's MCP server — which runs on Bun — often fails to spawn entirely,
while `chrome` and `barney` come up fine.

Inbound still works (the relay patch is independent), so messages arrive. But
there is no reply tool registered, so Barney physically cannot answer. He'll
narrate this to a terminal you can't see.

**Why**

Boot contends with Chromium, the inner Docker daemon, and npm installs. The
heaviest MCP server loses the race and exceeds its startup budget, and Claude Code
drops it silently. `barney-session.sh` already guards this with `MCP_TIMEOUT=60000`
and a dependency pre-warm — necessary but, under boot load, not sufficient.

**The fix**

Restart the session once the container has settled:

```bash
./barney voice --force
```

Starting on a settled container works reliably. This is still a manual step; a
durable fix would have `barney-session.sh` verify the Telegram child spawned and
retry.

**Diagnosing it — and the trap**

> `claude mcp list` will report Telegram `✔ Connected` while the tool is entirely
> absent from the live session. It probes by spawning a **separate process**, which
> succeeds fine. It tells you nothing about the running session.

Check for the actual child process instead:

```bash
SESS=$(docker exec barney pgrep -f "^claude --continue" | head -1)
docker exec barney ps --ppid "$SESS" -o pid,etime,cmd
```

You want three children: `chrome-devtools-mcp`, `channel/server.mjs`, and
`bun run --cwd …/telegram/<version>`. If the bun one is missing, this is your bug.

The true end-to-end test is simply to DM the bot. Note that the reply tool
re-registers on inbound channel activity — so **a single DM is often enough to
wake it**, no restart required, provided the bun process is alive.

---

## 4. Chrome dying across a container recreate

Not a channel bug, but it fails the same silent way and takes out Barney's browser
work, so it belongs here.

**The bug**

The Chrome profile lives at `~/.chrome-profile` on the `barney-home` volume, so it
**outlives the container**. Chromium locks the profile with the hostname+PID that
opened it. A recreate gives the container a new hostname, so the lock left by the
dead container looks live, and Chromium refuses to start rather than risk
corruption:

```
The profile appears to be in use by another Chromium process (597)
on another computer (509e2262d3d9)
```

The desktop comes up, noVNC works, `chrome-devtools-mcp` runs — but port 9222
never opens and Chrome MCP is dead. Nothing surfaces the failure.

**The fix**

`desktop.sh` now clears the stale `Singleton*` locks before launching. That block
is only reached when no Chromium is running, so any lock present is by definition
stale. This self-heals now; no action needed.

---

## 5. Renaming a `container/*.sh` script requires a rebuild

The Dockerfile bakes thin shims into `/usr/local/bin` — one per script name. Each
shim prefers the mounted source, so *editing* a script applies on the next restart
with no rebuild. **Renaming one does not.** The shim is named at build time.

This bit hard: `voice-session.sh` was renamed to `barney-session.sh` in the source,
but the image wasn't rebuilt. The old image had no `barney-session.sh` shim, so
`entrypoint.sh`'s autostart, `./barney voice`, and `./barney restart` all failed —
and it went unnoticed for weeks because the container simply hadn't restarted.

If you rename a script under `container/`, run `./barney rebuild`.

---

## Quick triage

Barney isn't answering on Telegram. In order:

```bash
# 1. Is the session even up?
docker exec barney tmux ls

# 2. Is the Telegram MCP server a child of it?  (NOT `claude mcp list` — see §3)
SESS=$(docker exec barney pgrep -f "^claude --continue" | head -1)
docker exec barney ps --ppid "$SESS" -o pid,cmd

# 3. Is the relay patch still applied?  (plugin updates revert it — see §1)
docker exec barney python3 /workspace/src/container/telegram-relay-patch.py

# 4. What does he think is happening?
docker exec barney tmux capture-pane -p -t voice -S -40
```

If §2 shows no bun child: `./barney voice --force`.

If everything looks right, just DM him — inbound activity re-registers the reply
tool, and the relay watchdog will re-inject anything that was dropped.

# Barney

A sandboxed Claude Code you drive from your phone by talking to it.

Claude runs in a Docker container with `--dangerously-skip-permissions`. It
reaches your Mac only through `./workspace` - nothing else on the machine
exists as far as it's concerned. Voice comes in through **barney-channel**, our
own Claude Code channel server: no third-party relay, no account, no cloud
dependency beyond a Cloudflare quick tunnel.

## How it fits together

```
your phone (browser)          your Mac                 docker container
┌─────────────────┐  HTTPS/WS ┌────────────┐          ┌──────────────────────┐
│ app.html        │──────────▶│ cloudflared│─:8790───▶│ barney-channel (MCP) │
│ Web Speech STT  │◀──────────│   tunnel   │          │   ▲ stdio            │
│ speechSynthesis │           └────────────┘          │ Claude Code          │
└─────────────────┘                                   │ --dangerously-skip…  │
                                                      │ /workspace           │
                                                      └──────────────────────┘
```

Speech-to-text and text-to-speech run **in your phone's browser** (Web Speech
API). Only text crosses the wire. The channel server is spawned by Claude Code
itself as an MCP stdio subprocess and doubles as the phone-facing HTTP/WS
server.

## Why a custom channel server

Claude Code channels (research preview) deliver pushed messages only between
turns - you can't interrupt a running task, and a busy agent goes silent for
minutes. barney-channel works around all three limits:

- **Blocking `reply`**: the reply tool speaks, then *waits*. Whatever you say
  next returns as the tool result - inside the same turn. Conversation, not
  walkie-talkie.
- **"stop" → ESC**: stop-words never reach Claude. The server sends an Escape
  keystroke to the tmux pane, aborting the turn like you would at the keyboard.
- **Progress without the model's help**: a `PostToolUse` hook POSTs each tool
  use to `/progress` (throttled, then spoken), and a heartbeat says "still
  working" after 90s of silence. Neither depends on Claude remembering to talk.

## Visible Chrome + natural voice

- **`./barney screen`** opens noVNC - a real Chrome running on a virtual screen
  inside the container. You watch Barney browse, and you can click in it
  yourself. He drives that *same* window through `chrome-devtools-mcp` (attached
  to its debug port), not a second invisible one.
- **Kokoro TTS** runs on CPU in the container and streams WAV to your phone, so
  Barney sounds human instead of robotic. No API key, no cloud. If Kokoro is
  down, the phone silently falls back to its own browser voice.

## Barney can edit his own image

`./docker` is bind-mounted into the container at `/workspace/docker`, so Barney
can extend his own Dockerfile (new tools, services, models).

**This is a real hole in the sandbox and it is deliberate.** He runs with
permissions skipped, so he can write anything into that Dockerfile - including
a rewrite of the token gate on his internet-facing endpoint. The build is the
review gate:

```bash
git diff docker/Dockerfile     # READ THIS
docker compose up -d --build   # only then
```

Port mappings still can't be changed from inside; those live in
`docker-compose.yml`, which is not mounted.

## Setup (one-time)

```bash
cp .env.example .env  # then set BARNEY_TOKEN (openssl rand -hex 8), or leave it empty to auto-generate
./barney build        # build the image
./barney login        # sign in to Claude Code inside the sandbox (needs a real terminal)
```

`BARNEY_TOKEN` in `.env` gates the phone endpoint. Everything else is optional
and user-provided: a Telegram bot token (for the Telegram channel), a Tailscale
account (for private networking), and any API keys your own workflows need.
Copy `docker-compose.override.yml` conventions to mount your own projects into
the sandbox without touching the public compose file.

## Using it

```bash
./barney voice        # starts session + tunnel, prints a URL
```

Open the printed URL on your phone (it has the token baked in). Hold the
button, talk, release. Say **"stop"** to abort whatever it's doing.

```bash
./barney attach       # watch it work (detach: ctrl-b d)
./barney tail         # one-shot peek
./barney stop         # end the session
```

The tunnel URL changes each time cloudflared restarts (free quick tunnels are
ephemeral). `./barney voice` reuses a running tunnel when it can.

## Security model

- The **container** is the blast-radius boundary: only `./workspace` is
  mounted; the agent runs as a non-root user.
- The **token** gates everything the channel serves (page, WebSocket,
  /progress). An ungated channel would be a prompt-injection vector - anyone
  reaching the URL could put text in front of an agent with permissions
  skipped. Don't share the URL; rotate the token in `docker-compose.yml`
  (`BARNEY_TOKEN`) if it leaks.
- The channel server itself is **root-owned inside the image**, so the agent
  can't rewrite the gate that protects it.
- Egress is wide open by choice. Don't point Barney at untrusted repos.

## Layout

```
barney                     host CLI - everything goes through this
Dockerfile                 node 24 + claude code + toolchain + channel server
docker-compose.yml         workspace mount, home volume, :8790, BARNEY_TOKEN
channel/server.mjs         the channel server (MCP + HTTP/WS + interrupt logic)
channel/app.html           the phone client (hold-to-talk, TTS, barge-in)
container/entrypoint.sh    per-start config sync + MCP registration
container/barney-session.sh launches Claude with both channels under tmux
config/CLAUDE.md           how Barney behaves and talks on a call
config/settings.json       PostToolUse → progress-ping hook
config/hooks/progress-ping.py
workspace/                 the only part of your Mac Barney can see
```

Infra lives outside `workspace/` on purpose: Barney can't see or edit his own
cage. Change something, then `./barney rebuild`.

## Known limits

- Channels are a research preview; the dev flag shows a consent prompt on each
  launch (`./barney voice` answers it automatically).
- Web Speech STT quality is phone-browser dependent. The upgrade path is local
  Whisper/Kokoro on the Mac with the phone streaming audio - the harness
  doesn't change.
- `reply` times out after 10 minutes of your silence; Barney ends the call
  rather than blocking forever.
```

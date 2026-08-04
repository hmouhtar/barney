# Barney

Barney is a sandboxed Claude Code instance controlled by voice from a phone.

Claude runs in a Docker container with `--dangerously-skip-permissions`. It
reaches the host only through `./workspace` - nothing else on the machine is
visible to it. Voice arrives through **barney-channel**, a custom Claude Code
channel server: no third-party relay, no account, no cloud dependency beyond a
Cloudflare quick tunnel.

The container image is plain Linux and runs on any Docker host (Linux, macOS, or
Windows). The only host-specific piece is an optional macOS auth helper,
described under [Setup](#setup-one-time).

## How it fits together

```
phone (browser)               host                     docker container
┌─────────────────┐  HTTPS/WS ┌────────────┐          ┌──────────────────────┐
│ app.html        │──────────▶│ cloudflared│─:8790───▶│ barney-channel (MCP) │
│ mic ──▶ /stt    │◀──────────│   tunnel   │          │   ├─▶ Whisper :8792  │
│ <audio> ◀─ /tts │           └────────────┘          │   ├─▶ Kokoro  :8791  │
└─────────────────┘                                   │   ▲ stdio            │
                                                      │ Claude Code          │
                                                      │ --dangerously-skip…  │
                                                      │ /workspace           │
                                                      └──────────────────────┘
```

Speech-to-text and text-to-speech both run **in the container**, not the browser,
so audio crosses the wire in both directions. The phone captures raw audio with
`getUserMedia` + `MediaRecorder` and POSTs it to `/stt`; spoken replies come back
from `/tts` and play through a single reused `<audio>` element, chunked by
sentence so Barney starts talking before the whole reply is synthesized. Whisper
and Kokoro are loopback-only — the channel server is the single token-gated front
door to both. The browser's own `speechSynthesis` survives only as a fallback,
used when no audio was heard at all.

The channel server is spawned by Claude Code itself as an MCP stdio subprocess and
doubles as the phone-facing HTTP/WS server.

## Why a custom channel server

Claude Code channels (research preview) deliver pushed messages only between
turns: a running task can't be interrupted, and a busy agent goes silent for
minutes. barney-channel works around all three limits:

- **Blocking `reply`**: the reply tool speaks, then *waits*. Whatever the user
  says next returns as the tool result - inside the same turn. Conversation, not
  walkie-talkie.
- **"stop" → ESC**: stop-words never reach Claude. The server sends an Escape
  keystroke to the tmux pane, aborting the turn as a keyboard user would.
- **Progress without the model's help**: a `PostToolUse` hook POSTs each tool
  use to `/progress` (throttled, then spoken), and a heartbeat says "still
  working" after 90s of silence. Neither depends on Claude remembering to talk.

## Visible Chrome + natural voice

- **`./barney screen`** opens noVNC - a real Chrome running on a virtual screen
  inside the container. The user watches Barney browse and can click in it
  directly. Barney drives that *same* window through `chrome-devtools-mcp`
  (attached to its debug port), not a second invisible one.
- **Kokoro TTS** runs on CPU in the container and streams WAV to the phone, so
  Barney sounds human instead of robotic. No API key, no cloud. If Kokoro is
  down, the phone falls back silently to its own browser voice.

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

## Running your own projects (Docker-in-Docker)

The sandbox runs a full second Docker daemon **inside** the container - real
Docker-in-Docker, not the host's socket. This lets Barney build and run whole
project stacks (`docker run`, `docker compose up`) fully isolated inside the
sandbox, separate from the host's Docker.

- The inner daemon is started by `container/barney-dockerd.sh`, invoked from the
  entrypoint through a narrow NOPASSWD sudo rule - the only root the `node` user
  is granted.
- `docker/Dockerfile` installs `docker.io` and adds `node` to the `docker`
  group, so the `docker` CLI works without further privilege.
- Daemon state lives in a named volume, so images and containers persist across
  container restarts.

Caveats:

- The `docker compose` plugin is not preinstalled; only the `docker` binary is.
  Fetch the standalone compose binary onto `PATH` if a project needs it.
- A compose file with a `build:` section may try to pull its image first and
  fail; pass `--build` to force a local build.
- Watch for `platform:` pins in third-party compose files when the host
  architecture differs.

## Setup (one-time)

```bash
cp .env.example .env  # then set BARNEY_TOKEN (openssl rand -hex 8), or leave it empty to auto-generate
./barney build        # build the image
./barney login        # sign in to Claude Code inside the sandbox (needs a real terminal)
```

`BARNEY_TOKEN` in `.env` gates the phone endpoint. Everything else is optional
and user-provided: a Telegram bot token (for the Telegram channel), a Tailscale
account (for private networking), and any API keys a given workflow needs. Copy
`docker-compose.override.yml` conventions to mount projects into the sandbox
without touching the public compose file.

**Auth across hosts.** On macOS, an optional LaunchAgent
(`host/barney-auth-sync.sh`) mirrors the Claude Code credential from the macOS
Keychain into the container on a schedule, keeping the agent logged in as the
host's own Keychain token refreshes. This helper is the only macOS-specific
part of Barney. On any other host, provide auth directly instead: set
`CLAUDE_CODE_OAUTH_TOKEN` (or an `ANTHROPIC_API_KEY`) in `.env`, or run
`./barney login` in a terminal.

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
container/desktop.sh       Xvfb + fluxbox + x11vnc + noVNC + headful Chrome
container/telegram-relay-patch.py  mirrors inbound Telegram to disk (see below)
container/barney-cron.py   persistent cron daemon + the relay watchdog
config/CLAUDE.md           how Barney behaves and talks on a call
config/settings.json       PostToolUse → progress-ping hook
config/hooks/progress-ping.py
config/tmux.conf           mouse scrolling + 50k scrollback in his session
workspace/                 the only part of the host Barney can see
docker-compose.override.yml  YOUR project mounts - gitignored, auto-merged
```

Infra lives outside `workspace/` on purpose: Barney can't see or edit his own
cage. Change something, then `./barney rebuild`.

Editing a `container/*.sh` script applies on the next restart — the baked shims
prefer the mounted source. *Renaming* one needs a rebuild, because the shim names
are fixed at build time.

## Getting messages through reliably

Inbound Telegram messages can be dropped, and outbound answers can silently never
leave — both look identical to Barney ignoring you. `container/` carries a relay
patch and a watchdog that reconcile inbound messages against the session
transcript and re-inject or nudge as needed.

**[docs/channel-reliability.md](docs/channel-reliability.md)** documents each
failure mode, the machinery that works around it, and a triage checklist. Worth
reading before you debug a silent Barney — notably, `claude mcp list` reports a
channel as connected while it is entirely absent from the running session.

## Known limits

- Channels are a research preview; the dev flag shows a consent prompt on each
  launch (`./barney voice` answers it automatically).
- STT and TTS run on container CPU (Whisper `:8792`, Kokoro `:8791`), so voice
  quality no longer depends on the phone's browser - but time-to-first-word does
  depend on how much CPU the container has. If Kokoro is down the phone degrades
  to its own browser voice rather than going silent.
- Browser `webkitSpeechRecognition` was removed on purpose: on iOS it fought the
  `<audio>` element for the audio session. `getUserMedia` + `MediaRecorder`
  coexists with playback, which is what makes half-duplex barge-in work.
- `reply` times out after 10 minutes of silence; Barney ends the call rather
  than blocking forever.

# Barney

Barney is a sandboxed Claude Code instance you drive by voice from your phone.

Claude runs in a Docker container with `--dangerously-skip-permissions`. Voice
arrives through **barney-channel**, a custom Claude Code channel server: no
third-party relay, no account, no cloud dependency beyond a Cloudflare quick
tunnel. Telegram works as a second door into the same session.

What he can see of your machine is exactly three things: `./workspace` (his
scratch space), this repo itself (so he can rewrite himself), and whatever
projects you choose to mount. Nothing else on the host exists to him. See
[Security model](#security-model) for what that does and doesn't buy you.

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
                                                      │ Claude Code (tmux)   │
                                                      │ --dangerously-skip…  │
                                                      │ /workspace           │
                                                      └──────────────────────┘
```

Speech-to-text and text-to-speech both run **in the container**, not the browser,
so audio crosses the wire in both directions. The phone captures raw audio with
`getUserMedia` + `MediaRecorder` and POSTs it to `/stt`; spoken replies come back
from `/tts` and play through a single reused `<audio>` element, chunked by
sentence so Barney starts talking before the whole reply is synthesized. Whisper
and Kokoro are loopback-only - the channel server is the single token-gated front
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

## Why tmux

Claude runs inside a tmux session called `voice`, and that is load-bearing - it
is not just so you can attach.

- **It survives your terminal.** The whole point is that you close the laptop and
  drive from your phone. The session outlives every SSH connection and every
  closed window.
- **It is the interrupt mechanism.** "stop" works because the channel server
  sends a literal Escape keystroke to the pane. Aborting a turn as a keyboard
  user would is the only thing that reliably interrupts a running agent.
- **It is the recovery mechanism.** When the Telegram relay watchdog finds a
  dropped message, it re-injects it with `tmux send-keys`. That path is the one
  delivery mechanism in this system that has never failed.
- **It answers its own consent prompts.** `barney-session.sh` drives the
  one-time prompts itself, which is what makes unattended auto-start possible.

`config/tmux.conf` is synced into place by the entrypoint *before* the session
starts, because tmux only reads its config when the server starts - after is too
late. It turns on mouse scrolling (trackpad, or a swipe over SSH from your phone)
and raises scrollback to 50k lines, since the default 2000 is a few minutes of a
busy agent turn. Trade-off worth knowing: with mouse mode on, a plain click-drag
selects into tmux's buffer instead of the terminal's - hold Option (macOS) or
Shift (most Linux terminals) for native selection.

```bash
./barney attach    # watch and type into the live session (detach: ctrl-b d)
./barney tail      # one-shot peek, no attach
```

## Two doors into one session

The same Claude process serves both channels, so restarting "the voice session"
restarts Telegram too - they are two doors into a single agent, not two agents.

- **Phone** (`server:barney`) - a live voice call: speech in, Kokoro out.
- **Telegram** (`plugin:telegram@claude-plugins-official`) - reaches you
  anywhere, needs no browser open, and survives the tunnel dropping.

Both channels can fail *silently* - a dropped inbound message and an answer
written to a terminal nobody reads look identical to being ignored. `container/`
carries a relay patch and a watchdog that mirror every inbound message to disk,
reconcile it against the session transcript, and re-inject or nudge as needed.

**Read [docs/channel-reliability.md](docs/channel-reliability.md)** before
debugging a silent Barney. Most useful thing in it: `claude mcp list` reports a
channel as connected while it is entirely absent from the running session,
because it probes from a separate process.

## Visible Chrome + natural voice

- **`./barney screen`** opens noVNC - a real Chrome running on a virtual screen
  inside the container. You watch Barney browse and can click in it directly.
  Barney drives that *same* window through `chrome-devtools-mcp` (attached to its
  debug port), not a second invisible one.
- **Kokoro TTS** runs on CPU in the container and streams WAV to the phone, so
  Barney sounds human instead of robotic. No API key, no cloud. If Kokoro is
  down, the phone falls back silently to its own browser voice.
- The Chrome profile lives on the home volume, so it **outlives the container**.
  `desktop.sh` clears the stale profile lock on start - without that, a recreate
  leaves a lock naming the dead container and Chrome refuses to boot while the
  desktop still looks healthy.

## Barney can edit his own image

The entire repo is mounted at `/workspace/src`, so Barney can rewrite his own
Dockerfile, entrypoint, channel server, this README, and the `barney` CLI. A
restart (not a rebuild) applies most of it, because the baked shims prefer the
mounted source.

**This is a real hole in the sandbox and it is deliberate.** He runs with
permissions skipped, so he can write anything into any of it - including the
token gate on his internet-facing endpoint. The gate is not the filesystem; the
gate is that **you** run the build from the host:

```bash
git diff                       # READ THIS
docker compose up -d --build   # only then
```

Two things that follow from the shim design:

- *Editing* a `container/*.sh` script applies on the next restart.
- *Renaming* one needs a rebuild - shim names are fixed at build time. A rename
  once went unnoticed for weeks because the container simply hadn't restarted.

## Running your own projects

Mount projects in `docker-compose.override.yml`, never in the tracked compose
file. Compose auto-merges the override and it is gitignored, so your host paths
stay out of the public repo:

```yaml
services:
  barney:
    volumes:
      - ${HOME}/path/to/project:/workspace/project
```

A bind mount is used rather than a symlink because a symlink's target path
doesn't exist inside the container - a bind mount actually crosses over, and
edits sync both ways.

New mounts need `docker compose up -d` (a recreate). `./barney restart` is only
`docker restart` and will not pick them up.

### Docker-in-Docker

The sandbox runs a full second Docker daemon **inside** the container - real
Docker-in-Docker, not the host's socket. This lets Barney build and run whole
project stacks (`docker run`, `docker compose up`) isolated inside the sandbox,
separate from the host's Docker.

- Started by `container/barney-dockerd.sh` through a narrow NOPASSWD sudo rule.
- `docker/Dockerfile` installs `docker.io` and adds `node` to the `docker` group.
- Daemon state lives on a named volume, so images persist across restarts.
- This is why the container is `privileged: true` - rootless nesting is blocked
  by Docker Desktop's kernel, so this is the working path. See
  [Security model](#security-model) for what that costs.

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
account (for private networking), and any API keys a given workflow needs.

**Auth across hosts.** On macOS, an optional LaunchAgent
(`host/barney-auth-sync.sh`) mirrors the Claude Code credential from the macOS
Keychain into the container on a schedule, keeping the agent logged in as the
host's own Keychain token refreshes. OAuth in a headless container cannot refresh
itself, which is why this exists. This helper is the only macOS-specific part of
Barney. On any other host, provide auth directly instead: set
`CLAUDE_CODE_OAUTH_TOKEN` (or an `ANTHROPIC_API_KEY`) in `.env`, or run
`./barney login` in a terminal.

The same helper also catches two silent failure modes on its schedule. First, a
running session can hold a token that was revoked after it started: the
credential file on disk still looks healthy, but every turn fails. It detects
this from the session's own transcript and heals it with a restart. Second, a
wedged usage-limit dialog can block the whole session on a keypress; it clears
this by confirming the safe, preselected option, never a digit, since a
mis-aimed digit could buy a plan upgrade. Any other dialog is left alone and
logged for you, not answered blind.

## Using it

```bash
./barney voice        # starts session + tunnel, prints a URL
```

Open the printed URL on your phone (it has the token baked in). Hold the button,
talk, release. Say **"stop"** to abort whatever it's doing.

The tunnel URL changes each time cloudflared restarts (free quick tunnels are
ephemeral). `./barney voice` reuses a running tunnel when it can.

### Command reference

```
barney build            Build the image
barney up               Start the container
barney login            Sign in to Claude Code inside the sandbox
barney auth-voice       Sign in to VoiceMode Connect (one-time OAuth)
barney voice [--force]  Start the voice session - then pick up your phone
barney screen           Watch and click along with Barney's Chrome (noVNC)
barney tailscale        Put the sandbox on your tailnet for phone SSH (login once)
barney attach           Watch/type into the running session (detach: ctrl-b d)
barney claude           Interactive Claude in the sandbox, no voice
barney shell            Bash shell in the sandbox
barney tail             Print what the voice session is doing right now
barney status           Show container + session state
barney stop             Stop the voice session
barney down             Stop and remove the container (home volume persists)
barney restart          Restart - applies Barney's edits to config/startup scripts
barney rebuild          Rebuild the image and recreate the container
barney nuke             Delete the container AND its home volume (full reset)
```

`voice --force` restarts an already-running session. Worth knowing: after a
container restart the Telegram channel sometimes loses the MCP startup race
during boot, and `./barney voice --force` on a settled container fixes it. See
[docs/channel-reliability.md](docs/channel-reliability.md).

### Scheduled work

`container/barney-cron.py` is a persistent cron daemon. Unlike Claude Code's
own `CronCreate` (session-only, wiped on every session restart), these jobs live
on disk in `/workspace/crons` and survive session *and* container restarts. It
also hosts the Telegram relay watchdog.

## Security model

Be clear-eyed about this one. The honest boundary is **the container**, and only
the container.

**What actually protects you**

- The container is the blast radius. Barney reaches the host through exactly
  three paths: `./workspace`, this repo at `/workspace/src`, and any project you
  mounted yourself. The rest of the machine does not exist to him.
- The token gates everything the channel serves (page, WebSocket, `/tts`,
  `/stt`, `/progress`). An ungated channel is a prompt-injection vector - anyone
  reaching the URL could put text in front of an agent with permissions skipped.
  Don't share the URL; rotate `BARNEY_TOKEN` in `.env` if it leaks.
- Port mappings live in `docker-compose.yml`. Barney can *edit* that file, but it
  only takes effect when **you** run compose from the host.

**What does not protect you**

- **The agent is effectively root inside the container.** `privileged: true` plus
  membership in the `docker` group makes escalation trivial. That power is
  confined to the Docker Desktop Linux VM, not your Mac - but do not think of the
  in-container user as unprivileged.
- **The agent can rewrite the token gate.** `channel/server.mjs` is served from
  the mounted source, not the baked image, and is writable by the agent. The
  token protects you from *outsiders*, not from Barney.
- **The agent can rewrite its own cage** - Dockerfile, entrypoint, compose file,
  and the `barney` CLI are all mounted and writable.

So the only real review gate is you reading `git diff` before running a build or
a compose command. Treat every host-side invocation as the moment of consent.

- Egress is wide open by choice. Don't point Barney at untrusted repos.

## Layout

```
barney                     host CLI - everything goes through this
docker/Dockerfile          node 24 + claude code + toolchain + channel server
docker-compose.yml         mounts, volumes, :8790/:6080, privileged, BARNEY_TOKEN
docker-compose.override.yml  YOUR project mounts - gitignored, auto-merged
channel/server.mjs         the channel server (MCP + HTTP/WS + interrupt logic)
channel/app.html           the phone client (hold-to-talk, mic capture, barge-in)
container/entrypoint.sh    per-start config sync + MCP registration
container/barney-session.sh launches Claude with both channels under tmux
container/desktop.sh       Xvfb + fluxbox + x11vnc + noVNC + headful Chrome
container/barney-dockerd.sh  the inner Docker daemon
container/kokoro-tts.py    local TTS service (:8791, loopback only)
container/whisper-stt.py   local STT service (:8792, loopback only)
container/telegram-relay-patch.py  mirrors inbound Telegram to disk
container/barney-cron.py   persistent cron daemon + relay watchdog
config/CLAUDE.md           how Barney behaves and talks on a call
config/settings.json       hook wiring: PreToolUse, PostToolUse, Stop
config/hooks/foreground-guard.py  PreToolUse - blocks slow Bash in the main
                            session unless backgrounded; subagents are exempt
config/hooks/progress-ping.py     PostToolUse - pings the phone's status bar
config/hooks/status-idle.py       Stop - flips the phone's status back to idle
config/tmux.conf           mouse scrolling + 50k scrollback in his session
host/barney-auth-sync.sh   optional macOS Keychain → container auth mirror
workspace/                 his scratch space
```

Infra lives outside `workspace/` on purpose - but it is still mounted at
`/workspace/src`, so "outside" means *organizationally*, not *inaccessibly*.

## Docs

- **[channel-reliability.md](docs/channel-reliability.md)** - how messages get
  dropped in both directions, the relay patch and watchdog that recover them, and
  a triage checklist for a silent Barney.
- **[hands-free-mode.md](docs/hands-free-mode.md)** - design analysis for
  talking to Barney without pressing anything. Not built yet.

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
- The Telegram channel can lose the MCP startup race during container boot; it
  comes up reliably with `./barney voice --force` once the container settles.

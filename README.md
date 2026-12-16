# Barney

**Barney is an AI agent harness for Claude Code and Codex.** It supports
subscription-based authentication and runs both agents in a full-access
Docker sandbox. Native Telegram integration maps each topic in a private
group to a project directory.

[![Tests](https://github.com/hmouhtar/barney/actions/workflows/test.yml/badge.svg)](https://github.com/hmouhtar/barney/actions/workflows/test.yml)
[![License](https://img.shields.io/badge/license-MIT-334155)](LICENSE)

Start a build at your desk, check it from your phone, then resume the same
Claude session on your Mac. If Telegram asks the bot to wait while a build
finishes, Barney can queue the reply on disk. Delivery can resume without
repeating the build or the model turn.

[Architecture](#architecture) · [Getting started](#getting-started) · [Telegram guide](docs/telegram-bridge.md) · [Development](docs/development.md)

## One topic, two conversations

Suppose the repository lives at `/workspace/projects/store`. Send `/add store`
in the group, then use the new topic.

```text
/claude
Run the checkout tests. Trace the first failure and leave the code alone.

codex: Review the payment callback for duplicate deliveries. Read only.
/status

Add a regression test for the failing checkout case.
```

The last message goes back to Claude. The Codex review has its own thread
and can run while Claude works. Both processes see the same working tree.
If the next step depends on the review, put the findings in a file or quote
them in the topic. Assign each file to one writer at a time.

## Architecture

```mermaid
flowchart TD
    TG["Telegram forum"] -->|updates| B["Bridge · asyncio"]
    B -->|chat, user and topic| Q["Project folder"]
    Q --> C["Claude Agent SDK"]
    Q --> X["Codex CLI · JSON events"]
    C --> O["Reply outbox"]
    X --> O
    O --> L["Group rate limiter"]
    L -->|replies| TG
    S["Scheduled turns"] --> B
    C -. MCP .-> M["macOS worker"]
    C -. MCP .-> K["SketchUp Ruby API"]
```

The [bridge](bridge/barney_bridge/bot.py) runs one Telegram poller. Inside a topic, each runner has its own queue. A burst of messages
can become one prompt. A slow turn in one project leaves other topics free
to work. All topics share the same outbound Telegram budget.

[Hermes](docs/hermes.md) runs alongside the bridge for its dashboard and
provider sessions. Its Telegram platform stays disabled. The optional
[Mac worker](docs/mac-helper.md) handles one native task at a time.
The [SketchUp plugin](docs/sketchup.md) operates on the open model and
groups a script's edits into one undo step by default.

### What happens when a connection drops?

| Event | Decision | Implementation |
| --- | --- | --- |
| A long reply stalls halfway through | Save the parts before sending. Remove each acknowledged part. Resume deferred delivery from the first remaining part. | [Outbox](bridge/barney_bridge/telegram_io.py) |
| Telegram times out after a send | If delivery is uncertain, stop retrying that reply. A duplicate is possible if the process dies between acknowledgement and saving state. | [Delivery tests](bridge/tests/test_delivery.py) |
| Five topics report progress at once | Cap group traffic at 18 calls per minute. Progress yields after 10 calls and whenever a reply is waiting. | [Outbound](bridge/barney_bridge/telegram_io.py) |
| A scheduled turn comes due offline | Dispatch it on startup. Remove it before execution. A crash in that gap can lose the turn. | [Scheduler](bridge/barney_bridge/schedule.py) |
| The Mac worker stops responding | Report the blocker after 60 seconds without progress. End a stalled job after 30 minutes. Preserve its last summary and leave replay to the operator. | [Supervisor](mac/host.py) |

The bridge stores folder mappings and session IDs in `state.json` on the home
volume. [Claude history linking](bridge/barney_bridge/sessions.py) also lets
the Mac and container resume the same Claude transcript. Conflicting copies
go into a separate directory for inspection.

## Getting started

> [!WARNING]
> Barney is for a trusted operator. Compose runs a privileged container with
> writable source and project mounts. Both runners bypass interactive approval
> checks. A topic selects a directory and history. It provides no filesystem
> isolation. Read the [trust model](docs/security.md) before mounting a project.

You need Docker with Compose, a private Telegram group with Topics enabled,
a bot that can manage topics, and a login for the runner you plan to use.
For subscription access, sign in with your Claude or ChatGPT account and
leave the API keys in `.env` empty. API keys use separate billing.
The native integrations are optional.

1. Prepare the checkout. Keep an existing `.env` if you have one.

   ```sh
   cp -n .env.example .env
   chmod 600 .env
   mkdir -p workspace/projects/store
   ```

2. Set `BARNEY_TELEGRAM_BOT_TOKEN` and `BARNEY_TELEGRAM_OWNER_ID` in
   `.env` for the first Hermes bootstrap. Keep `BARNEY_RUNTIME=hermes`.

   ```sh
   docker compose config --quiet
   docker compose up -d --build
   ./barney status
   ```

3. Use `./barney login` for Claude Code or `./barney login-codex` for Codex.
   For Hermes with AGY, run
   `docker compose exec barney bash /workspace/src/container/agy-login.sh`
   if sign-in is required.

4. Follow [bridge setup](docs/telegram-bridge.md#set-up) to create the
   private `config.env` inside the container. Set the bot token, group ID
   and allowed user IDs there. Claude is the default. Set
   `DEFAULT_AGENT=codex` to change it.

   ```sh
   docker compose exec barney bash /workspace/src/container/telegram-bridge.sh start
   docker compose exec barney bash /workspace/src/container/telegram-bridge.sh status
   ```

5. Send `/add store` in the group. In the new topic, send `/status` and
   check the directory and agent. Ask it to list the top-level files.
   That last step checks a real round trip through the runner.

### Controls

| In Telegram | Effect |
| --- | --- |
| `/codex` or `/claude` | Select the topic's default runner. |
| `codex:` or `claude:` | Route one message without switching the default. |
| `! <message>` | Interrupt an active Claude turn and run the new message next. |
| `/stop` | Stop active work and discard queued messages in the topic. |
| `/new` | Clear both conversation IDs when the topic is idle. Files stay in place. |
| `/link <folder>` | Connect an existing topic to a project directory. |

On the host, use `./barney status`, `./barney logs` and `./barney shell`
for diagnostics. On macOS, `./barney dashboard` opens the
[local dashboard](http://localhost:9119) and copies its password to the
clipboard. Use `./barney link-sessions` to share local Claude history.

## Inside the repository

| Path | Responsibility |
| --- | --- |
| [bridge/](bridge/) | Telegram updates, per-runner queues, sessions, scheduling and delivery |
| [container/](container/) · [docker/](docker/) | Startup, browser housekeeping, nested Docker and image build checks |
| [config/](config/) · [patches/](patches/) | Hermes defaults and upstream changes, including [continuation and usage accounting](docs/hermes-agy-adapter.md) |
| [mac/](mac/) · [sketchup/](sketchup/) · [host/](host/) | Native session supervision, model automation and optional credential sync |
| [workspace/](workspace/AGENTS.md) | Shared operating instructions. Project contents stay local. |

### Run the tests

Python 3.11+ and uv are enough for the local suites. They use fake API
responses and loopback servers. No bot login or desktop session is required.

```sh
(cd bridge && uv sync --locked && .venv/bin/python -m unittest discover tests)
python3 -B -m unittest discover -s mac/tests
python3 -B -m unittest sketchup/test_mcp_server.py
python3 container/test/chrome-tab-cleanup.test.py
```

The [development guide](docs/development.md) covers the additional provider
checks that run against the installed Hermes environment.

<details>
<summary>Applying changes to a running instance</summary>

Wait for active jobs to finish before restarting a service.

| Changed | Apply |
| --- | --- |
| Bridge Python or launcher | `docker compose exec barney bash /workspace/src/container/telegram-bridge.sh restart` |
| Workspace instructions | Start a fresh session. |
| Hermes startup or SOUL | `docker compose restart barney` |
| Image dependencies or patches | `docker compose up -d --build` |
| Mounts, ports or Compose environment | `docker compose up -d --force-recreate` |

Bootstrap fills missing settings in the existing Hermes profile. Use
[Hermes settings](docs/hermes.md) to change saved choices.

</details>

[MIT License](LICENSE)

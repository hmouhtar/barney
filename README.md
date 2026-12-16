# Barney

Barney is an AI agent harness for Claude Code and Codex. It supports
subscription-based authentication and runs both agents in a full-access
Docker sandbox. Its native Telegram integration assigns a project directory
to each topic in a private group.

[![Tests](https://github.com/hmouhtar/barney/actions/workflows/test.yml/badge.svg)](https://github.com/hmouhtar/barney/actions/workflows/test.yml)
[![License](https://img.shields.io/badge/license-MIT-334155)](LICENSE)

[Installation](#installation) · [Telegram commands](#telegram-commands) · [Architecture](#architecture) · [Security](docs/security.md) · [Development](docs/development.md)

## Telegram message routing

The bridge sends each message to the default agent for the topic.
Use `/claude` or `/codex` to change the default. Use a prefix to select
an agent for a single message.

For example, send these messages in sequence in a project topic.

| Message | Result |
| --- | --- |
| `/claude` | The bridge sets Claude Code as the default agent. |
| `Run the checkout tests.` | Claude Code runs the tests in the project directory. |
| `codex: Review the payment callback for duplicate deliveries.` | Codex reviews the callback in the same directory. |
| `Report the failed tests.` | Claude Code resumes its session and reports the test results. |

Claude Code and Codex have separate conversation histories. To give Claude
Code the results of a Codex review, include the results in your message
or save them in a project file.

Both agents can run at the same time. They can change the same files.
Wait for one agent to finish before you ask the other to edit those files.

## Installation

> [!WARNING]
> Docker Compose starts a privileged container. Both agents can write to
> mounted host directories without interactive approval. A Telegram topic
> selects the working directory. It does not restrict file access.
> Read the [security guide](docs/security.md) before you mount a project.

### Requirements

- Docker with Docker Compose
- A private Telegram group with Topics enabled
- A Telegram bot with permission to manage topics
- A Claude or ChatGPT account with access to the selected agent

### Container configuration

1. Open a terminal in the repository root.
2. Run these commands to prepare the configuration file and an example
   project directory. The `-n` option preserves an existing `.env` file.

   ```sh
   cp -n .env.example .env
   chmod 600 .env
   mkdir -p workspace/projects/store
   ```

3. Set the following values in `.env`.

   | Variable | Value |
   | --- | --- |
   | `BARNEY_RUNTIME` | `hermes` |
   | `BARNEY_TELEGRAM_BOT_TOKEN` | The bot token from BotFather |
   | `BARNEY_TELEGRAM_OWNER_ID` | Your numeric Telegram user ID |

   For subscription access, leave `ANTHROPIC_API_KEY` and `OPENAI_API_KEY`
   empty. API keys use separate billing.

4. Validate the configuration.

   ```sh
   docker compose config --quiet
   ```

5. Build the image and start the container.

   ```sh
   docker compose up -d --build
   ./barney status
   ```

### Agent authentication

Run the command for each agent you intend to use. Complete the sign-in
procedure for that account.

| Agent | Host command |
| --- | --- |
| Claude Code | `./barney login` |
| Codex | `./barney login-codex` |

If the optional Hermes Antigravity provider requires authentication, run
`docker compose exec barney bash /workspace/src/container/agy-login.sh`.

### Telegram bridge configuration

1. Follow the [Telegram setup procedure](docs/telegram-bridge.md#set-up)
   to configure the bot and the private group.
2. Create `/home/node/.barney-bridge/config.env` in the container with
   file permissions `600`. Set `TELEGRAM_BOT_TOKEN`, `CHAT_ID` and
   `ALLOWED_USERS`. The bridge uses Claude Code by default. To use Codex
   as the default, set `DEFAULT_AGENT=codex`.
3. Start the bridge from the host.

   ```sh
   docker compose exec barney bash /workspace/src/container/telegram-bridge.sh start
   docker compose exec barney bash /workspace/src/container/telegram-bridge.sh status
   ```

4. Send `/add store` in the Telegram group.
5. Send `/status` in the new topic. Verify that the directory is
   `/workspace/projects/store` and that the correct agent is selected.
6. Send `List the files in the current directory.` Verify that the agent
   returns the directory contents or reports an empty directory.

## Telegram commands

| Command | Function |
| --- | --- |
| `/add <folder>` | Create a topic for an existing directory under `/workspace/projects`. |
| `/link <folder>` | Assign an existing topic to a project directory. |
| `/status` | Show the directory, default agent, session IDs and queue status. |
| `/claude` or `/codex` | Set the default agent for this topic. |
| `claude:` or `codex:` | Send one message to the specified agent. |
| `! <message>` | Interrupt the active Claude Code request and process this message next. |
| `/stop` | Stop active tasks and discard queued messages in this topic. |
| `/new` | Clear the Claude Code session ID and Codex thread ID when the topic is idle. Keep the project files. |

See the [Telegram bridge guide](docs/telegram-bridge.md) for scheduling,
attachments and background tasks.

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

The [Telegram bridge](bridge/barney_bridge/bot.py) polls Telegram for
updates. It checks the group ID and sender ID before it processes a message.
It uses the topic ID to select the project directory. Each agent has a
separate queue in each topic.

The bridge stores the directory mappings and session IDs in `state.json`
on the home volume. The [session manager](bridge/barney_bridge/sessions.py)
can share Claude Code history between macOS and the container. It saves
conflicting copies in a separate directory for review.

[Hermes](docs/hermes.md) provides the dashboard and manages provider
sessions. Its Telegram interface stays disabled to prevent a second process
from polling the same bot.

The optional [Mac worker](docs/mac-helper.md) processes one native task at
a time. The [SketchUp plugin](docs/sketchup.md) operates on the open model.
By default, you can undo all changes from a script in one operation.

### Delivery and recovery

| Condition | System response |
| --- | --- |
| Telegram delays a reply | The [outbox](bridge/barney_bridge/telegram_io.py) saves each part before transmission. Delivery resumes at the first part without an acknowledgement. |
| A request times out after transmission | The bridge stops [automatic retries](bridge/tests/test_delivery.py) if it cannot confirm delivery. A crash after acknowledgement but before the state update can cause a duplicate. |
| Multiple topics send updates | The [rate limiter](bridge/barney_bridge/telegram_io.py) permits 18 calls per group in 60 seconds. It skips progress updates after 10 calls or while a reply waits. |
| A scheduled task becomes due while the bridge is offline | The [scheduler](bridge/barney_bridge/schedule.py) starts the task when the bridge restarts. It removes the task from the schedule before execution. A crash between these operations can cause the task to be lost. |
| The Mac worker makes no progress | The [supervisor](mac/host.py) reports the task as blocked after 60 seconds. It ends the task after 30 minutes without progress. Review the last summary before you submit the task again. |

## Host commands

| Command | Function |
| --- | --- |
| `./barney status` | Check the container and services. |
| `./barney logs` | Monitor the container logs. |
| `./barney shell` | Open a shell in the container. |
| `./barney dashboard` | Open the [local dashboard](http://localhost:9119) on macOS and copy its password to the clipboard. |
| `./barney link-sessions` | Share Claude Code session history between the Mac and the container. |

## Repository structure

| Path | Contents |
| --- | --- |
| [bridge/](bridge/) | Telegram message processing, queues, session management and scheduling |
| [container/](container/) | Startup scripts, browser maintenance and runtime tests |
| [docker/](docker/) | Image definition, nested Docker configuration and build checks |
| [config/](config/) | Default Hermes configuration and instructions |
| [patches/](patches/) | Changes to Hermes and its [Antigravity adapter](docs/hermes-agy-adapter.md) |
| [mac/](mac/) | Native macOS worker and supervisor |
| [sketchup/](sketchup/) | SketchUp plugin and MCP server |
| [host/](host/) | Optional credential synchronization |
| [workspace/AGENTS.md](workspace/AGENTS.md) | Shared agent instructions |

## Local tests

Install Python 3.11 or later and `uv`. Run the following commands from
the repository root. The tests use simulated API responses and local
servers. They do not require a bot login or a desktop session.

```sh
(cd bridge && uv sync --locked && .venv/bin/python -m unittest discover tests)
python3 -B -m unittest discover -s mac/tests
python3 -B -m unittest sketchup/test_mcp_server.py
python3 container/test/chrome-tab-cleanup.test.py
```

The [development guide](docs/development.md) includes additional tests
for the installed Hermes environment.

<details>
<summary>Configuration and software updates</summary>

Wait for active tasks to finish before you restart a service.

| Changed component | Required action |
| --- | --- |
| Bridge code or launcher | Run `docker compose exec barney bash /workspace/src/container/telegram-bridge.sh restart`. |
| Workspace instructions | Start a new session. |
| Hermes startup scripts or SOUL | Run `docker compose restart barney`. |
| Image dependencies or patches | Run `docker compose up -d --build`. |
| Mounts, ports or Compose environment | Run `docker compose up -d --force-recreate`. |

At startup, Hermes adds missing settings to the profile. To change an
existing value, use the [Hermes configuration procedure](docs/hermes.md).

</details>

[MIT License](LICENSE)

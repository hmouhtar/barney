# Telegram bridge

The bridge maps each Telegram topic to a directory under
`/workspace/projects`. It sends each request to the Claude Agent SDK or
the Codex CLI. The selected agent runs in the project directory.
The bridge returns the result to the original topic.
See [agent selection](#codex-messages).

## Claude Code session configuration

A Claude Code session uses the following resources.

- Claude Code's own system prompt. The bridge appends only a short Telegram
  note (`telegram_note` in `bridge/barney_bridge/runner.py`).
- User, project, and local settings, so `~/.claude/settings.json` applies,
  including the model and `bypassPermissions`.
- `CLAUDE.md` files and the user's MCP servers, for example Chrome DevTools.
- Extra tools on the `telegram` MCP server: `send_file` sends a file or image
  to the topic, and `schedule_turn`, `list_scheduled`, and `cancel_scheduled`
  manage scheduled turns.
- The user-wide `mac` MCP server connects topics to a dedicated native Claude
  Code session on the Mac. Its tools are `mac_status`, `mac_request`,
  `mac_result`, `mac_permission`, and `mac_stop`. See the
  [Mac bridge guide](mac-helper.md#test-in-a-telegram-topic) for setup, native
  permissions, explicit user replies, and cooperative stop behavior. The Mac
  session survives closing Terminal. Report `stalled` or `needs_local_input`
  diagnostics instead of silently waiting or submitting duplicate work.

## Service configuration

- The image installs the bridge's locked Python dependencies in
  `/opt/barney-bridge/.venv`. The code runs from `/workspace/src/bridge`.
  A code change needs only a bridge restart.
- `container/hermes-start.sh` starts the bridge at boot through
  `container/telegram-bridge.sh`. The bridge starts only when its config holds
  a bot token.
- The bridge runs in the tmux session `telegram-bridge`. The launcher restarts
  it after a crash. Use the launcher's `start`, `stop`, `restart`, `status`,
  and `logs` commands.
- Hermes must not poll the same bot. Keep `platforms.telegram.enabled: false`
  in `/home/node/.hermes/config.yaml`.

## Set up

1. Create the bot with BotFather. Turn off its group privacy mode
   (`/setprivacy`, then `Disable`) so that it receives all topic messages.
2. Create a Telegram group, turn on Topics, and add the bot as an admin with
   the "Manage topics" right.
3. Create `/home/node/.barney-bridge/config.env` in the container.
   Set the file permissions to `600`. Replace each placeholder with its value.

   ```text
   TELEGRAM_BOT_TOKEN=<token from BotFather>
   CHAT_ID=<group ID, starts with -100>
   ALLOWED_USERS=<your numeric Telegram ID>
   ```

4. Run `bash /workspace/src/container/telegram-bridge.sh start`, or restart
   the container.
5. Send `/add <folder>` in the group for each project that needs a topic.
6. Run `./barney link-sessions` on the Mac.

## Private state

The bridge keeps its state on the home volume in `/home/node/.barney-bridge`.
Never commit these files.

| Path | Purpose |
| --- | --- |
| `config.env` | `TELEGRAM_BOT_TOKEN`, `CHAT_ID` (the group), `ALLOWED_USERS`, `PROJECTS_ROOT`, `GENERAL_FOLDER`, and the optional `DEFAULT_AGENT`, `CLAUDE_MODEL`, `CLAUDE_EFFORT`, `CODEX_MODEL` and `CODEX_EFFORT` |
| `state.json` | Topic mapping, agent override, Claude session and Codex thread IDs |
| `claude-oat` | Optional private token from `claude setup-token`. Keep mode 600. The launcher reads it on each start. |
| `schedule.json` | Scheduled turns |
| `outbox.json` | Replies that wait to be sent again |
| `interrupted.json` | Waiting messages saved at a restart. Removed at the next start |
| `last_update` | ID of the last Telegram update, so that repeated updates are skipped |
| `inbox/<folder>/` | Files and photos the user sent |
| `bridge.log` | Bridge diagnostics. Treat these logs as private. |

The bridge reads `config.env` itself and drops inherited Telegram bot token
variables before it starts a runner. Keep the group private. Every member
can read replies. Tool activity omits shell arguments and search text.
File names, model output and attachments can still contain private data.

The bridge passes the model and effort on every turn, also when it resumes a
session. Without them, a resumed session keeps the model it last used, for
example after `/model` in a Mac session that shares the topic's history. An
empty `CLAUDE_MODEL` or `CLAUDE_EFFORT` uses `~/.claude/settings.json`
(`model`, `effortLevel`). An empty `CODEX_MODEL` or `CODEX_EFFORT` uses
`~/.codex/config.toml`. A Codex model can need a newer Codex CLI than the
image has: Codex rejects it with "not supported when using Codex with a
ChatGPT account". `/status` shows the models and efforts in use.

## Topics and commands

The General topic of the group runs in `/workspace/projects/general`. Other
topics are listed in `state.json`.

| Command | Effect |
| --- | --- |
| `/new` | Start a new conversation in this topic |
| `/stop` | Interrupt the current turn and drop the messages that wait |
| `/codex` | Send this topic's messages to Codex (`claude:` still asks Claude once) |
| `/claude` | Send this topic's messages to Claude again (`codex:` still asks Codex once) |
| `/status` | Show the folder, session, model, state, current step, and waiting messages |
| `/add <folder>` | Create a topic for a folder under `/workspace/projects` |
| `/link <folder>` | Link the current topic to a folder |

`/add` and `/link` do not create folders. The folder must exist in
`/workspace/projects`:

- For a project on the Mac, mount it as `/workspace/projects/<name>` in
  `docker-compose.override.yml`, then recreate the container.
- For work that only Barney uses, create the folder in
  `workspace/projects/` of this repository. No restart is necessary.

Then send `/add <name>` in the group, and run `./barney link-sessions` on the
Mac. A topic that you create in Telegram yourself has no folder until you send
`/link <name>` in it.

Albums and long pastes that Telegram splits arrive as one prompt. Files from
the user are saved in the inbox, and their paths go into the prompt. A sticker
counts as a file, because Telegram can turn an image into a sticker.

## Scheduled turns

The bridge scheduler stores tasks on disk. A task can run after the
Claude Code session that created it has ended.

### Schedule a task

In the project topic, ask Claude Code to perform a task at a specified
time. Include the date, time and time zone. Claude Code calls
`schedule_turn` with two parameters.

| Parameter | Value |
| --- | --- |
| `at` | An ISO 8601 timestamp with a UTC offset, for example `2026-10-22T09:00:00-04:00`. The bridge rejects a timestamp without an offset. |
| `prompt` | The task instructions and the information necessary to execute them later. |

To inspect or cancel a task, ask Claude Code in the same topic.
The `list_scheduled` and `cancel_scheduled` tools apply only to that topic.

### Task execution

1. `schedule_turn` saves the job in
   `/home/node/.barney-bridge/schedule.json`.
2. The bridge checks the file every 30 seconds (`_run_schedule` in
   `bridge/barney_bridge/bot.py`).
3. When a job is due, the bridge removes it from the file. Then it puts the
   prompt in the topic's queue, the same way as a message from the user. The
   prompt starts with `[Scheduled turn <id>, set on <date>]`.
4. The topic runs a normal turn with the agent selected at dispatch time.
   The agent resumes its own history. The answer goes to the topic.

The scheduler runs only while the bridge is active. At startup, the bridge
processes overdue tasks. It removes each task before execution to prevent
duplicate execution. If the bridge stops after removal, the task can be lost.
If a directory has no topic, the bridge discards the task and logs the error.

### Limits

- A job runs once. For a repeat, Claude can schedule the next job during the
  scheduled turn.
- If the topic is busy, the job waits and runs after the current turn, with
  any other waiting messages.
- Claude Code's `CronCreate` timers do not work in topics. They live only in
  the session, and the session ends with the turn. The Telegram note in the
  system prompt tells Claude to use `schedule_turn`.

### Schedule inspection

```sh
docker exec barney cat /home/node/.barney-bridge/schedule.json
docker exec barney grep -i "scheduled job" /home/node/.barney-bridge/bridge.log
```

The code is `bridge/barney_bridge/schedule.py` (the job file) and
`_schedule_tools` in `bridge/barney_bridge/runner.py` (the tools).

### Browser maintenance

The bridge also runs the Chrome tab cleanup every 12 hours. This is a fixed
task, not a scheduled turn. See
[Hermes operation](hermes.md#scheduled-chrome-tab-cleanup).

## Delivery

The [delivery module](../bridge/barney_bridge/telegram_io.py) controls
outgoing requests for all topics in the group.

- **Rate limit.** The bridge permits 18 API calls in 60 seconds. It waits
  at least one second between calls. Edits, deletions and reactions count
  toward the limit.
- **Progress updates.** The bridge skips progress updates after 10 calls
  in 60 seconds, during a rate limit delay or while a reply waits.
  Each topic updates its status at most once every 5 seconds.
  Progress updates do not trigger notifications.
- **Rate limit delay.** The bridge suspends group traffic for 1 to 300
  seconds after a rate limit error. A send operation waits up to 60 seconds.
  For longer delays, the bridge defers delivery.
- **Outbox.** The bridge saves each final reply in `outbox.json` before
  transmission. It removes each part after Telegram acknowledges receipt.
  After a delay or restart, delivery resumes at the first remaining part.
  The bridge adds "♻️ Recovered reply" to the recovered message.
  It makes up to three delivery attempts.
- **Duplicate prevention.** The bridge skips previously processed Telegram
  updates. If a timeout leaves the delivery status unknown, the bridge
  stops automatic retries. A crash before the bridge saves an
  acknowledgement can cause a duplicate.
- **Final replies.** If the SDK result has no text, the bridge uses the last
  explicit final assistant answer. It does not use tool progress or subagent
  text. Results from injected background notifications do not end the user's
  turn. If no final answer arrived, the bridge reports that completion is
  unconfirmed. It never substitutes "Done." or replays the task to get a reply.
- **Background tasks.** Background agents and background commands run in the
  Claude Code process of the session. If they still run when Claude replies,
  the bridge posts the reply and keeps the session open. When a task ends,
  Claude Code runs a notification turn. The bridge posts its final message to
  the topic as a new message. A message that the user sends in this time goes
  to the same session, with no queued notice. If a notification turn runs, the
  message waits until it ends. If Claude Code answers the message inside a
  notification turn, no result follows for it, so the bridge stops waiting for
  one after 60 quiet seconds. The session closes when no
  background task is left. If no notification turn starts within 60 seconds,
  the bridge posts which task ended. Background work with no progress for 2
  hours is ended. `/stop` ends the background work. `/status` shows the tasks
  that still run. `/new` waits until they end.
- **Deleted topics.** If the topic of a reply is gone, the reply goes to
  General with the topic name.
- **Length.** Parts are measured in Telegram's UTF-16 units after the HTML
  conversion, so that no part is too long.
- **Restarts.** `telegram-bridge.sh stop` sends SIGTERM. The bridge tells
  each busy topic that its turn stops, and saves the messages that wait. They
  run after the next start.
- **Health check.** Every 90 seconds, the bridge asks Telegram for its status.
  If updates wait at Telegram on two checks in a row, or three checks fail,
  the poll is stuck. The bridge then exits, and the launcher starts it again.
- **Stuck turns.** A turn with no activity for 30 minutes is stopped.
- **Files.** Files over 20 MB, the bot download limit, are not downloaded.
  Claude is told that the file was too large.

## Message queues and interruptions

- **Activity indicator.** The bridge refreshes the Telegram typing
  indicator every four seconds during a request. It suspends updates
  during a rate limit delay.
- **Status message.** A silent "⏳ Working" message shows the time, the last
  note, and the last steps. After Claude sends a file, the status message is
  posted again below the file. The old one is deleted. The status message
  also shows how many messages wait.
- **Queued messages.** A message sent while Claude works waits for the turn.
  The bridge replies once with "⏳ Queued", the elapsed time, and the current
  step. More messages in the same wait edit this notice. The notice is
  deleted when the waiting messages start. They run together in one turn.
- **Interrupt with "!".** A message that starts with `!` interrupts the
  current turn. The bridge removes the `!`. The interrupted turn posts its
  reply with "⏭ Interrupted for your newer message". Then the new message runs,
  together with the other waiting messages. Claude is told that the user
  interrupted it. Use `!` also in a photo caption.
- **Stop.** `/stop` interrupts the turn and drops the waiting messages. The
  bridge tells how many it dropped.

## Sessions

The bridge stores Claude Code history in `<project>/.claude-sessions/`.
Claude Code stores history in `~/.claude/projects/<path-slug>/`. The slug is the
folder path with every non-alphanumeric character replaced by `-`. The same
project has a different path in the container and on the Mac, so each side
has its own slug. Both slugs are symlinks to `.claude-sessions`, which is the
same bind-mounted folder on both sides. Claude's project memory moves with the
history.

- The bridge creates the container links at startup and on `/add` and `/link`.
- Run `./barney link-sessions` on the Mac after you add a topic. It creates the
  Mac links for every topic folder.
- Existing history on either side is moved into `.claude-sessions`. A different
  file with the same name goes to `.claude-sessions/conflicts/<side>/`.
- In a Git repository, `/.claude-sessions/` is added to `.git/info/exclude`.
  Transcripts can contain secrets and client code. Never commit them.
- The code is `bridge/barney_bridge/sessions.py`.

To continue a topic's conversation on the Mac, run `claude --resume` in the
project folder. The bridge resumes the session ID in `state.json`. A turn that
you add on the Mac is part of that session, so the topic sees it next time. Do
not write to the same session from Telegram and the Mac at the same time. Each
side keeps its own copy of the conversation in memory, so the two branches
diverge, and a later resume follows only one of them.

If the stored session is missing, the bridge starts a new one. `/new` clears
the stored ID.

## Codex messages

Use `/codex` to select Codex as the default agent for the topic.
Use `/claude` to select Claude Code. A `codex:` or `claude:` prefix
selects the agent for one message. Use `/status` to check the selection.

The bridge stores topic overrides in the `agent` field of `state.json`.
Topics without an override use `DEFAULT_AGENT` from `config.env`.
The topic default also applies to scheduled tasks and photos without
captions.

Codex reads instructions from `AGENTS.md`. The [Codex runner](../bridge/barney_bridge/codex.py)
sets `project_doc_fallback_filenames`
so that Codex reads `CLAUDE.md` if `AGENTS.md` is absent.

- **Thread management.** The bridge runs `codex exec` in the topic's
  folder and saves the thread ID in `state.json` as `codex_thread_id`. The next
  `codex:` message resumes it with `codex exec resume`. If the thread is gone,
  a new one starts. `/new` clears both the Claude session and the Codex thread.
- **Separate histories.** Claude and Codex do not see each other's messages.
  They share only the files in the folder.
- **Concurrent requests.** Codex can process a request while Claude Code
  runs. The bridge queues additional Codex requests. It combines messages
  that arrive together into a single request.
  A silent "⏳ Codex working" status shows progress. The reply starts with
  **Codex**.
- **Permissions.** Codex uses `--dangerously-bypass-approvals-and-sandbox`.
  Claude Code uses `bypassPermissions`. Both agents can write to mounted
  host projects.
- **Files.** Codex sends a file by putting a `MEDIA:/absolute/path` line in its
  final message. The bridge removes the line, sends the file with the same rules
  as `send_file`, and adds a warning to the reply if a file cannot go. The bridge
  repeats this rule on every Codex turn.
- **Stop.** `/stop` ends Codex and the commands it started. `!` does not
  interrupt Codex. A run with no event for 30 minutes is stopped.
- **Albums.** A caption prefix applies to that item. Other items use the topic
  default. Select the agent before uploading an album to keep the items together.
- **Login.** Codex uses its own login in `/home/node/.codex/auth.json`
  (`./barney login-codex`). It is separate from Claude's.

## Authentication

- **Telegram:** only users in `ALLOWED_USERS`, in the group `CHAT_ID`, can use
  the bridge. A private message gets a pointer to the group.
- **Claude:** the CLI uses the subscription login in
  `/home/node/.claude/.credentials.json`. The host LaunchAgent
  (`host/barney-auth-sync.sh`) copies a fresh token from the Mac Keychain every
  20 minutes. `ANTHROPIC_API_KEY` must stay empty in the container. A set API
  key takes precedence over the subscription login and bills the API account.
- Anthropic permits the unmodified Claude Code CLI, and the Agent SDK for
  individual use, with the owner's own subscription.

## Development

Run the unit tests from the repository root:

```sh
(cd bridge && uv sync --locked && .venv/bin/python -m unittest discover tests)
```

After you change `bridge/pyproject.toml`, run `uv lock` in `bridge/` and
rebuild the image. After a code change, run
`bash /workspace/src/container/telegram-bridge.sh restart` in the container.
A restart stops turns in progress.

The bridge uses the first `claude` on `PATH`. Set `BARNEY_CLAUDE_CLI` to use
another CLI.

## Limitations

- Voice messages arrive as audio files. Nothing transcribes them.

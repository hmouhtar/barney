# Telegram bridge

Barney's Telegram bot is served by the bridge in `bridge/`. Each topic in the
configured forum group maps to one folder under `/workspace/projects`. A
message runs in that folder through the Claude Agent SDK or the Codex CLI.
The bridge posts the final answer back to the topic. See [agent selection](#codex-messages).

A Claude topic session behaves like `claude` started in its folder:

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

## How it runs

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
3. Create `/home/node/.barney-bridge/config.env` in the container with mode
   600:

   ```sh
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

A topic can schedule a turn for later, for example to check results in two
days. The bridge has its own scheduler for this. It is not Hermes cron and not
Claude Code's `CronCreate`.

### Use

Ask Claude in a topic, for example "check the results on Thursday morning".
Claude calls `schedule_turn` with:

- `at`: an ISO 8601 time with a UTC offset, for example
  `2026-10-22T09:00:00-04:00`. A time without an offset is refused.
- `prompt`: what to do then. Claude writes it so that it makes sense on its
  own days later.

To see or remove jobs, ask the topic. Claude uses `list_scheduled` and
`cancel_scheduled`. These tools show only the jobs of that topic.

### How a job runs

1. `schedule_turn` saves the job in
   `/home/node/.barney-bridge/schedule.json`.
2. The bridge checks the file every 30 seconds (`_run_schedule` in
   `bridge/barney_bridge/bot.py`).
3. When a job is due, the bridge removes it from the file. Then it puts the
   prompt in the topic's queue, the same way as a message from the user. The
   prompt starts with `[Scheduled turn <id>, set on <date>]`.
4. The topic runs a normal turn with the agent selected at dispatch time.
   The agent resumes its own history. The answer goes to the topic.

The bridge process is the only thing that runs jobs. Nothing runs them while
the bridge is stopped:

- A job that comes due while the bridge is down runs at the next start.
- A job is removed before it runs, so a crash cannot run it twice. A crash
  during the turn loses that turn.
- A job for a folder that has no topic is dropped and logged.

### Limits

- A job runs once. For a repeat, Claude can schedule the next job during the
  scheduled turn.
- If the topic is busy, the job waits and runs after the current turn, with
  any other waiting messages.
- Claude Code's `CronCreate` timers do not work in topics. They live only in
  the session, and the session ends with the turn. The Telegram note in the
  system prompt tells Claude to use `schedule_turn`.

### Check from a shell

```sh
docker exec barney cat /home/node/.barney-bridge/schedule.json
docker exec barney grep -i "scheduled job" /home/node/.barney-bridge/bridge.log
```

The code is `bridge/barney_bridge/schedule.py` (the job file) and
`_schedule_tools` in `bridge/barney_bridge/runner.py` (the tools).

### Housekeeping

The bridge also runs the Chrome tab cleanup every 12 hours. This is a fixed
task, not a scheduled turn. See
[Hermes operation](hermes.md#scheduled-chrome-tab-cleanup).

## Delivery

The bridge copies how Hermes's Telegram adapter handles delivery. The code is
`bridge/barney_bridge/telegram_io.py`.

- **One allowance for the group.** Telegram allows about 20 messages a
  minute in a group, and edits, deletes, and reactions count. All topics
  share this allowance. Every call goes through one limiter: at least 1 second
  apart, and at most 18 in 60 seconds.
- **Progress gives way.** Progress edits are skipped when the group is busy,
  flooded, or past 10 calls in 60 seconds, or when a reply is waiting. Each
  topic edits its progress at most every 5 seconds, and less often when
  several topics work. Progress messages are silent.
- **Flood cooldown.** After a flood error, nothing is sent to the group for
  the time that Telegram asks (1 to 300 seconds). A send waits through a
  cooldown of up to 60 seconds.
- **Outbox.** A final reply is saved in `outbox.json` before it is sent. Each
  part is removed when Telegram accepts it. A reply that cannot be sent now,
  for example during a long cooldown, is sent again later and also after a
  restart. It starts with "♻️ Recovered reply" and continues from the first
  part that did not arrive. A reply is tried 3 times.
- **No duplicates.** A request that timed out may have arrived, so it is not
  sent again. Telegram updates that arrive again after a restart are skipped.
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

## Busy topics

The bridge copies the busy feedback of Hermes's gateway (`gateway/run_busy.py`).

- **Typing.** The topic shows "typing…" for the whole turn. The bridge
  refreshes it every 4 seconds, as Hermes does every 2 seconds. During a flood
  cooldown it is not sent.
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

Each topic's conversations live in its project, in `<project>/.claude-sessions/`.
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

A message that starts with `codex:` runs in the Codex CLI for one turn.
A message that starts with `claude:` requests Claude Code for one turn. The code is
`bridge/barney_bridge/codex.py`.

`/codex` in a topic turns this around for that topic: messages without a
prefix go to Codex, and a message that starts with `claude:` goes to Claude.
`/claude` switches the topic back. The choice is saved in `state.json` as
`agent`. `DEFAULT_AGENT=codex` in `config.env` does the same for every topic
without its own choice. Scheduled turns and photos of an album without a
caption also go to the topic's agent. `/status` shows where messages go. Codex reads a folder's `AGENTS.md`,
and the bridge tells it to read `CLAUDE.md` when there is no `AGENTS.md`
(`project_doc_fallback_filenames`).

- **One Codex thread per topic.** The bridge runs `codex exec` in the topic's
  folder and saves the thread ID in `state.json` as `codex_thread_id`. The next
  `codex:` message resumes it with `codex exec resume`. If the thread is gone,
  a new one starts. `/new` clears both the Claude session and the Codex thread.
- **Separate histories.** Claude and Codex do not see each other's messages.
  They share only the files in the folder.
- **Next to Claude.** A Codex message does not wait for Claude's turn. Codex
  messages wait for each other, and messages that arrive together run as one.
  A silent "⏳ Codex working" status shows progress. The reply starts with
  **Codex**.
- **Permissions.** Codex has the same freedom as Claude: it runs with
  `--dangerously-bypass-approvals-and-sandbox`, as Claude runs with
  `bypassPermissions`. Both can write to mounted host projects.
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

## Known gaps

- Voice messages arrive as audio files. Nothing transcribes them.

# Hermes operation

The [Telegram bridge](telegram-bridge.md) polls the bot. Hermes provides
the dashboard and manages provider sessions. Keep
`platforms.telegram.enabled: false` in Hermes while the bridge runs.
The Hermes Telegram procedures in this guide apply only to installations
that use the Hermes Telegram interface.

The image installs Hermes v0.22.2 in `/opt/hermes` at commit
`d923a5eb487a17c0a68801bba9ef0f56c81040a8`. This version uses a Python 3.14
virtual environment and the native OpenAI Responses runtime for Codex.
The image applies the AGY provider patches separately.

See the [README](../README.md) for installation and host commands.

## Configuration and state

The profile home is `/home/node/.hermes`. It stores `config.yaml`, the private
`.env`, `SOUL.md`, sessions, logs, skills, and memories. Barney bootstrap:

- Adds missing defaults from `config/hermes-config.yaml`.
- Keeps the built-in browser toolset disabled in favor of Chrome MCP.
- Copies `config/hermes-SOUL.md` to the profile home when it differs.
- Copies the pinned Antigravity provider plugin.
- Resolves the Telegram token/owner from Compose variables, then from the
  values that the profile `.env` already holds. The legacy token file is a final
  token fallback. A valid owner is still required.
- Supplies dashboard credentials and an existing OpenCode Zen key privately.

Changing a source default does not overwrite a key already in live config.
Use Hermes settings for an existing profile. Direct dashboard edits to SOUL are
replaced at the next startup unless the source SOUL receives the same change.

## Models and providers

The repository default is `antigravity` / `gemini-3.1-pro-high`. Live selections
can differ. Use `/status` to inspect the session and `/model` to open the picker.

```text
/model muse-spark-1.3 --provider opencode-zen
/model gemini-3.1-pro-high --provider antigravity
```

An explicit provider switch without `--global` is session scoped. Add `--global`
to persist the profile default, or `--session` to state the session scope
explicitly. Prefer the picker for other available models. Availability and quota
come from the selected provider.

Barney applies `patches/hermes-session-model-recovery.patch` to the pinned
Hermes release. Recovery rebuilds the topic's nonsecret model override from
the durable session metadata instead of falling back to the profile default.
An active runtime fallback is not saved as the requested model. Delegated
workers keep a `subagent` source, and worker result IDs cannot replace their
parent's Telegram route as if they were compression continuations. The image
build runs `container/test/hermes-session-model-recovery.test.py`, including
stale-route recovery, cold reload, and worker result rejection.

Bootstrap reads an existing Zen API credential from
`/home/node/.local/share/opencode/auth.json` and supplies `OPENCODE_ZEN_API_KEY`
to Hermes. It does not print the key or copy it into source. If this credential
is absent, configure OpenCode Zen through Hermes provider setup. Changing the
Hermes model does not start the OpenCode CLI.

OpenAI/Codex sessions use Hermes's native Responses runtime (`model.openai_runtime:
auto`, equivalent to `/codex-runtime off`). In Telegram, select a Codex model with
`/model`; Hermes uses its own OAuth credential in `/home/node/.hermes/auth.json` and
its own reasoning setting, tools, and session transcript. There is no Codex
App Server subprocess or Codex CLI sandbox on this route. The profile has a
local terminal backend and `approvals.mode: "off"`; Hermes still retains its
built-in hardline block for catastrophic commands. Docker is available inside
Barney's privileged container, not as unrestricted access to the macOS host.

### Codex authentication and model discovery

Hermes and Codex CLI have separate OAuth stores. `./barney login-codex` and
`codex logout` affect `/home/node/.codex/auth.json`; they do not switch the
existing Hermes account. Different accounts or workspaces can have different
model access. Keep tokens in their own stores; copying refresh tokens between
clients can invalidate another client's session.

To switch the Hermes account, run on the Mac:

```sh
./barney shell
hermes auth logout openai-codex
hermes auth add openai-codex
exit
```

Complete the device login with the intended account and workspace. After
active work finishes, run `./barney restart`. In the target Telegram topic,
run `/model --refresh`, then select an available model. For a session switch:

```text
/model gpt-6.1-sol --provider openai-codex --session
```

An accepted model switch or a picker entry does not prove backend access.
OpenAI lists `gpt-6.1-sol` as the current Sol slug in its
[Codex release notes](https://learn.chatgpt.com/docs/changelog).
Hermes can include compatibility fallback entries that were not returned by
the live catalog. Availability depends on the selected account, workspace,
and rollout. See OpenAI's [model availability guide](https://learn.chatgpt.com/docs/enterprise/workspace-model-availability).

The pinned release includes Hermes PR
[#119436](https://github.com/NousResearch/hermes-agent/pull/119436): catalog requests
try `client_version=99.0.0`, then fall back to `0.0.0` on a non-200 or empty
response. The picker and context probe share that logic. It changes discovery;
it does not grant account access.

Upstream now scopes the Codex catalog cache to the selected account identity.
Routine token refreshes and unrelated Claude or CLI credential changes preserve
the cache; an account switch invalidates it. The former Barney catalog and cache
patches are superseded and removed. The Docker build runs the upstream model,
catalog, cache, and request-header regressions with temporary test dependencies.

Codex models listed in `agent.reasoning_overrides` default to `high` across
topics, including existing topics after the gateway restarts. A session-specific
`/reasoning` selection takes precedence. Use `/reasoning high` to select high
for the current topic, or `/reasoning reset` to return to its configured default.
Source defaults fill missing settings; change the persistent profile config
when an existing override needs updating.

Codex on the Mac and Codex in the container keep separate histories.
Hermes does not resume a native Codex thread. Keep session archives private.

AGY uses Google's OAuth login. Its adapter does not send image pixels to Gemini.
A saved attachment is not evidence that this route can inspect it.
See [AGY safeguards](hermes-agy-adapter.md) for usage accounting, concurrency,
text buffering, and the difference between token counters and subscription quota.

## Dashboard

Open <http://localhost:9119> or run `./barney dashboard` on the Mac. The username
is `barney`. The host command copies the password to the macOS clipboard.
Keep the password in a private credential manager and out of shared terminals.

The host publishes port 9119 on `127.0.0.1` only. The server binds to all
interfaces inside the container and requires its login. Bootstrap keeps private
password/hash/signing files in `/home/node/.barney`; Hermes receives the password
hash and signing secret. These are private operational stores, not source files.
Changing only the password file does not refresh an existing hash or a saved
vault entry. Credential rotation requires updating them together.

The production web UI is built into the image. The startup script uses
`hermes dashboard --host 0.0.0.0 --port 9119 --no-open --skip-build`.
Logs are in `/home/node/.hermes/logs/dashboard.log`.

## Instruction files

`config/hermes-SOUL.md` owns Hermes identity and the parent Telegram coordinator
policy. `workspace/AGENTS.md` owns shared operational rules for every engine and
worker. `workspace/CLAUDE.md` points Claude to those rules.
Do not copy the whole AGENTS file into SOUL.

The pinned Hermes revision loads them as follows:

| Agent path | SOUL | Workspace/project instructions |
| --- | --- | --- |
| Telegram parent | Loaded from its profile home, even when gateway context discovery is skipped | Normal discovery at the configured cwd; Barney uses `/workspace` |
| CLI | Loaded unless `--ignore-rules` is active | Discovery at the resolved cwd unless rules are disabled |
| Dashboard/TUI chat | Loaded unless `HERMES_IGNORE_RULES` is active | Discovery at the selected/resolved cwd; this can differ from `/workspace` |
| `delegate_task` child, including background children | Not inherited | Child prompt loads project context from a valid workspace hint, with SOUL skipped; best effort |

Project discovery uses the first matching type: `.hermes.md`/`HERMES.md`, then
an AGENTS directory chain, then cwd `CLAUDE.md`, then Cursor rules. Discovery can
be disabled, fail, hit a size limit, or choose a different project. SOUL therefore
instructs the parent to read `/workspace/AGENTS.md` when it is not loaded and to
include that path in child handoffs. Shared security rules cannot live only in
SOUL because delegated children do not receive it.

Prompts are cached for an agent/session. File edits are not a promise of immediate
reload. After current work finishes, start a fresh session for instruction
changes. Source SOUL also needs startup synchronization before that session.

Evidence in `/opt/hermes`: `agent/system_prompt.py` (`_identity_parts`,
`_context_files_part`); `agent/prompt_builder.py` (`build_context_files_prompt`);
`gateway/run_turn_runner.py` (`_build_fresh_agent`);
`hermes_cli/cli_agent_setup_mixin.py`; `tui_gateway/server.py`;
`tools/delegate_tool.py` and `tools/delegate_tool_progress.py`.

## Delegation, schedules, and memory

The profile uses `display.busy_input_mode: steer`: new messages reach a busy
foreground turn at its next processing boundary. A running tool can still delay
processing. Bootstrap migrates Barney's old `queue` default once, then preserves
later explicit choices. Use `/bg` for independent work. The pinned model-facing
`delegate_task` runs top-level tasks
in the background automatically. Its old `background=true` option is deprecated
and is not in the advertised schema.

Codex App Server also exposes its own `spawn_agent` collaboration tool. The
Telegram parent must not use that tool for top-level background work. Codex can
finish the child after its parent turn ends, but Hermes does not create an async
delivery obligation for that native child. Use Hermes `delegate_task`, which
tracks the child for completion delivery to the originating Telegram topic.
Confirm successful dispatch before ending the parent turn. A completion event
does not by itself finish the user's goal: verify the result and continue
unfinished authorized work. Internal notifications must not become new tasks.
Replacing the parent session can lose pending deliveries. Record active child
IDs and unfinished work before an intentional session change, then reconcile
available results and the project task record in the new session.

Source defaults allow four concurrent children, 250 iterations per child, and
one spawn depth. Check the persistent profile for effective limits. Those
limits do not deduplicate tasks or impose
a token budget. The parent checks active work before dispatch and steers an
existing child for corrections. Workers execute their bounded task; they do not
act as the Telegram coordinator. Instruction rules are behavioral guidance,
not an enforced task lock or exactly-once execution guarantee.

Hermes has no cron jobs. Its scheduler cannot deliver to Telegram while its
Telegram platform is disabled. Telegram topics schedule follow-ups with the
bridge's `schedule_turn` tool. See [Telegram bridge](telegram-bridge.md).

Use Hermes memory tools for durable facts and user-requested memories.
The source default `auxiliary.background_review.enabled=false` disables
automatic memory/skill reviews. Check the persistent profile for the effective
setting. It does not disable explicit memory tools. Claude and
Codex memory stores remain separate historical state.

## Troubleshooting

### Unsupported model or wrong account

HTTP 400 with "not supported when using Codex with a ChatGPT account" is a
backend rejection for that account and request. Repeated retries or a cache
refresh do not grant access. Hermes can mark the rejected model as unavailable
until restart. Select an entitled model, or switch the Hermes account using
the steps above before restarting the idle gateway.

Check Hermes authentication separately from `codex login status`. Inspect
account and plan metadata privately; do not print either authentication file.
If the same account works in the official CLI, compare the effective workspace,
model ID, runtime, and fresh error before concluding that the subscription
lacks access.

### Different model menus across Telegram topics

The Telegram adapter stores interactive model-picker state by chat ID, so
opening a picker in another topic of the same group can replace the first
picker's state. This remains in v0.21.5. Use a freshly opened picker in the
intended topic, or type `/model gpt-6.1-sol --provider openai-codex --session`
there. Updating the account or refreshing the catalog does not isolate picker
state across topics.

### No final reply or stalled background work

Check `/status`, fresh container output, and
`/home/node/.hermes/logs/gateway.log` and `agent.log`. A process or acknowledgment
does not establish completion. Check active child state and the project task
record before dispatching again. Inspect partial changes before retrying work
that could have external effects.

The previous gateway revision dropped completions whose parent session was replaced,
logging "targets permanently-gone session" and "terminally dropping delivery".
Results remain in delegation records in `state.db` (`async_delegations`). Recover
and review those results before rerunning work. The coordination prompt permits
verification and follow-up; it does not repair the gateway delivery mechanism.
Avoid replacing a parent with live children when practical.

v0.21.5 periodically re-offers pending completions whose owner process died.
That recovery addresses process loss; do not assume it can recover a result
already marked dropped after its parent session was replaced.

Use `/new` for a fresh conversation after instruction changes or when starting
from a recorded handoff. It resets active conversation context; it is not a
delivery fix. Preserve unfinished work before using it.

### Service checks after restart

Startup can take several minutes under container load. Check current gateway
state in `/home/node/.hermes/gateway_state.json`, including `updated_at`, process
identity, and Telegram state. An old "connected" entry may belong to the prior
process. Confirm the new gateway is connected before claiming recovery. Do not
restart repeatedly while normal initialization is still progressing.

Before maintenance, check both foreground `active_agents` and live
`async_delegations` in `state.db`; an idle foreground can still have a working
child. The reversible `gateway.drain_control.write_drain_request` gate stops
new user turns without interrupting existing work or blocking internal
completion delivery. New messages are rejected with a resend notice, not queued.
Wait for children and pending deliveries to finish before restarting, and clear
the marker afterward with `clear_drain_request`. A SIGUSR1 restart does not
provide the same protection for live async children.

### Chrome MCP screenshot errors or timeouts

Chrome MCP attaches to the desktop browser at `http://127.0.0.1:9222`. The
configured `--workspace /workspace` permits screenshot and diagnostic files in
mounted projects. Without a configured root, Chrome MCP restricts these files
to its temporary directory and reports `Access denied` for project paths.
Update the persistent profile as well as the source default. Apply the arguments
with `/reload-mcp` in an idle Telegram topic and approve its one-time confirmation.
This reconnects the shared MCP server and refreshes cached agents; coordinate
browser work first. Restarting Barney after active work finishes also applies them.

The Chrome MCP server has one tool queue shared by Telegram topics and workers.
A slow screenshot can delay unrelated browser tools until Hermes's 180-second
timeout opens its temporary failure circuit. That error does not establish that
Chrome or the MCP process crashed. Check fresh logs and `list_pages` after the
retry interval. Coordinate browser workers, pass the intended `pageId` on every
page tool, and verify a screenshot before continuing a batch. Inspect partial
site changes and saved output before repeating work.

## Verification

### Scheduled Chrome tab cleanup

The Telegram bridge runs `/workspace/src/container/chrome-tab-cleanup.py`
every 12 hours with Hermes's Python, which has the `websockets` dependency.
The last run time is in `/home/node/.barney-bridge/tab-cleanup-last`.
No container restart is needed for helper changes. The shared workspace rules
also tell agents to close their own completed-task tabs through Chrome MCP.

The helper keeps five recent observed tabs and the desktop-selected tab. It also
keeps pages with edited forms, editors, embedded iframes, or playing media. It
only considers tabs observed unchanged and unprotected for at least 12 hours. Missing or changed
observations restart that waiting period. Busy or unverifiable gateway state
and active background delegations prevent closure. Chrome MCP attaches to all
pages and emulates DOM focus. Selection is read from the desktop's actual active
window, and attachment alone is not used as an activity signal. An unreadable
desktop selection prevents closure.

To retain additional tabs, add one URL glob per line to
`/home/node/.hermes/chrome-tab-cleanup-keep.txt`, for example
`https://example.com/dashboard*`. Logs contain counts and skip reasons only.

```sh
docker exec barney /opt/hermes/.venv/bin/python /workspace/src/container/chrome-tab-cleanup.py --dry-run
```

The first observation run seeds age tracking and closes nothing. A busy run can
be skipped, and an unreadable tab is retained. This is a conservative cleanup
policy, not a hard tab-count limit. Running `claude` or `codex` processes,
which include bridge turns, prevent closure.

### Runtime checks

```sh
./barney status
./barney hermes-doctor
docker exec barney /opt/hermes/.venv/bin/python /workspace/src/container/test/hermes-antigravity-continuity.test.py
```

The adapter tests use no Google quota. A running process does not establish
message delivery. Check fresh gateway logs for Telegram polling health and use
a user-initiated Telegram task for an end-to-end check. Do not start a second
poller to test the same bot.

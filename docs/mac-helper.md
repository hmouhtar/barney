# Mac bridge

Barney sends tasks to a dedicated, interactive Claude Code session on the Mac.
That session plans the work, uses its native tools, and sends results back.
The bridge only transports tasks, status, permission replies, and results.
It has no custom click driver, planning loop, or model classifier.

The path is Telegram topic → Barney → Mac channel → native Claude Code → result.
The existing SketchUp bridge is unchanged.

## Install and start

Run these commands from this repository on the Mac:

```sh
./mac/install.sh
./mac/host.sh
```

The installer prepares `~/.barney/mac-bridge/project`. It copies the security
instructions from `mac/project/CLAUDE.md` and prepares the project's settings
and MCP configuration. It installs the `com.barney.mac-bridge` user LaunchAgent.
The supervisor keeps the dedicated `barney-mac` tmux session alive. It checks
every five seconds and starts a missing session. The native session continues
its project conversation with `--continue` and uses `--permission-mode auto`.

`./mac/host.sh` opens Terminal and attaches to that session. Closing Terminal
only detaches; the Mac worker keeps running. Do not start a second worker.
The Mac must remain awake and logged in. Native consent, API failures, or a
long-running tool can still block work. The supervisor reports blocked work and
ends it after a limit. See [Blocked work](#blocked-work).

The launcher uses native auto permission mode and the custom `barney` channel:

```text
--dangerously-load-development-channels server:barney
```

Custom channels are a Claude Code research preview. Claude Code asks to confirm
this flag on every launch. The supervisor accepts that one warning, "Loading
development channels", when "I am using this for local development" is
selected, so the worker comes back after a restart without local input. It
answers once per worker process, and only when no other selection is on screen.
It matches the dialog's text, so if a Claude Code update changes that text, the
worker stops at `needs_local_input` until `CHANNEL_WARNING` in `mac/host.py` is
updated. This flag permits the custom channel; it does not disable tool
permission checks. See [Claude Code channels](https://code.claude.com/docs/en/channels).

Computer Use asks "Computer Use wants to control these apps" before it controls
an app, and the answer lasts only as long as that worker process. During a
task, the supervisor picks "Allow for this session" when SketchUp is the only
app listed, so SketchUp tasks do not stall after a restart. It reads the screen
again before Enter and waits 15 seconds before it answers again. Prompts for
any other app, or for SketchUp with other apps, wait for the user.

## Enable native computer use

In that Mac Claude Code session, run `/mcp`. Select the built-in `computer-use`
server and enable it. This setting is saved for the project. Follow Claude
Code's prompts for macOS Accessibility and Screen Recording permissions.
Restart Claude Code if its prompt requires this after Screen Recording access.

Native computer use requires an eligible Mac setup and an interactive session.
It is not available with `claude -p`. Claude Code also asks for app access during
the session. See [native computer-use setup](https://code.claude.com/docs/en/computer-use).

The old **Barney Mac Helper.app** has no role in this design. Do not grant
Python desktop permissions for this bridge. The installer retires the old app's
LaunchAgent only when it is safe to stop and renames its file to `.plist.disabled`.
It preserves the old app and historical state. It does not remove macOS
permission entries or change permissions for other apps.

## Test in a Telegram topic

The user-wide `mac` MCP server provides:

| Tool | Purpose |
| --- | --- |
| `mac_status` | Check the bridge and native session state |
| `mac_request` | Send a task, topic, and request ID |
| `mac_result` | Read progress, permission requests, and results |
| `mac_permission` | Forward an explicit user permission decision |
| `mac_stop` | Pause new tasks and request a cooperative stop |

The shared instructions in `/workspace/AGENTS.md` explain this flow. If a topic
cannot find the tools, start a fresh topic conversation with `/new`.

First send:

> Use mac_status to check the Mac bridge and native Claude Code session.
> Do not operate any apps yet.

Then test with a small task:

> Use the Mac bridge to open Calculator and calculate 2+2. Report the result.
> Do not change files or operate other apps.

For DemoStudio:

> Continue the DemoStudio task through the Mac bridge. Check mac_status,
> then send the relevant task and model context with mac_request. Use the
> native Mac Claude Code session for app work. Ask me if permission is needed.

Native Claude Code owns desktop behavior. The bridge adds no separate
background clicking implementation and does not change native permission rules.
Test the needed app behavior before depending on unattended work.

## Requests and replies

Call `mac_status` before work. The transport being online does not prove that
native computer use is enabled or that app permissions are granted.

Use `mac_request` with the user's actual `task`, a stable `topic`, and a unique
`request_id`. Include the relevant project and model context. Keep the returned
`job_id` and poll `mac_result`. Reuse the request ID only for an identical
request after uncertain delivery. Do not submit duplicates while work is active.

The host session uses the channel's ready and reply tools to report its state
and results. Barney must report that evidence accurately. A queued request or
a connected channel does not mean the task succeeded.

The host sends questions through the channel to the original Telegram topic.
Interactive question and plan-mode tools are disabled to avoid hidden terminal
questions. If it returns `needs_approval` without a native `permission_id`, ask
the user and send their answer in a follow-up task with a new request ID.

For a native permission request, show its reason to the user. Only after the
user answers, call `mac_permission` with the matching `job_id`, `permission_id`,
and `decision` of `allow` or `deny`. Do not invent consent. Native startup and
OS prompts can still require local input; report that requirement.

## Security rules

The host project's `CLAUDE.md` defines task scope and security instructions.
Edit the source at `mac/project/CLAUDE.md`, then apply it with the installer.
Claude Code's native auto mode makes tool permission decisions. The bridge
does not call a separate classifier or automatically approve permission prompts.
See [Claude Code permission modes](https://code.claude.com/docs/en/permission-modes).

The project prompt and auto mode are distinct controls. The prompt guides the
session. Native permission handling governs tool approval. Neither the prompt
nor this transport is an OS sandbox. Existing native permissions still apply.

## Stop and recovery

`mac_stop` pauses new bridge work and sends a cooperative stop request to the
host session. It does not guarantee that a tool already running will stop.
It does not undo completed work. To stop the dedicated native session locally:

```sh
./mac/host.sh stop
./mac/host.sh resume
```

`stop` ends the worker process, then its tmux session, and sets `SUSPENDED`
and `PAUSED`. Killing the tmux session alone leaves Claude Code running. If the
supervisor finds a worker that answers on the port without a tmux session, it
ends that worker unless it is busy, then starts a new session.
`resume` clears those markers so the supervisor can start the worker again.
Check the affected app after an interruption. An external process can outlive
the terminal session. Do not assume that lack of a reply means no action occurred.

If readiness is absent for 60 seconds, the supervisor writes `needs_local_input`
to the shared `host-status.json`. `mac_status` can show this diagnostic even
when the channel HTTP server is unavailable. Open `./mac/host.sh` to inspect
native startup or permission prompts. The supervisor answers only the two
prompts described above.

After ten minutes without a reply, `mac_result` reports `stalled` and its
reason. Report the blocker instead of polling endlessly. The request is not
replayed or declared complete. Inspect the native session before retrying
work. Use the same request ID only for uncertain delivery.

## Blocked work

Only one task runs at a time. A task that cannot continue must not hold the
queue. The supervisor checks the active task every five seconds.

Progress is one of these two signals:

- The worker sent a `reply`.
- The terminal shows a screen that it did not show before during this task.
  Working Claude Code shows a running timer, so each screen is new. A waiting
  prompt blinks between the same screens, so it is not progress.

These signals do not depend on the words on the screen. The words only select
the reason and the advice. A still screen that the supervisor does not know is
also blocked.

| Reason | Meaning | What the user does |
| --- | --- | --- |
| `permission_prompt` | A prompt waits on the Mac screen. | Answer it on the Mac with `./mac/host.sh`. |
| `permission_request` | A relayed permission request waits. | Answer it in the Telegram topic. |
| `login_expired` | Claude Code shows "Login expired" or "Please run /login". | Nothing at first. See the recovery below. |
| `usage_limit` | Claude Code shows "Usage limit reached". | Wait for the reset time, then send the task again. |
| `no_progress` | No reply, no new screen, and no known text. This includes a task that never started. | Inspect the session with `./mac/host.sh`. |
| `no_reply` | The screen moves, but no reply came. | Inspect the session with `./mac/host.sh`. |
| `job_limit` | The task ran longer than the limit for one task. | Send the remaining work as a smaller task. |
| `not_ready` | The worker did not start. | Inspect the session with `./mac/host.sh`. |

The limits are constants at the top of `mac/host.py`:

| Constant | Value | Effect |
| --- | --- | --- |
| `BLOCKED_AFTER` | 60 seconds | No progress for this time: the task is reported as blocked. |
| `BLOCK_LIMIT` | 30 minutes | No progress for this time: the task ends. The user has this time to answer a prompt. |
| `REPLY_LIMIT` | 60 minutes | No reply for this time: the task ends, also when the screen moves. |
| `JOB_LIMIT` | 12 hours | No task runs longer than this. |
| `START_LIMIT` | 5 minutes | A worker that is not ready for this time is restarted. |
| `RESTART_CAP` | 6 hours | The longest wait between those restarts. |

An expired login or a usage limit ends the task after 60 seconds. An approval
cannot repair them. In the recorded tasks, the longest wait between two replies
of a working task was 6 minutes. Each longer wait was a prompt or an expired login.

When a task is blocked:

1. The supervisor writes `state: blocked` to `host-status.json`. The report
   has `job_id`, `reason`, `detail`, `action`, `since` and `ends_at`.
   The supervisor reads terminal text locally. Only the classification and
   fixed guidance enter the report. Inspect the terminal on the Mac for details.
2. `mac_status` shows this report as `supervisor`. `mac_result` shows it as
   `blocked`. A second task gets "busy" with the same reason.
3. The Mac shows one notification for each blocked task.
4. Barney tells the user the detail, the action and the end time.

When a task reaches a limit:

1. The supervisor records the task as `failed` with a `reason`. The summary
   says that the task may be partly done. `last_summary` keeps the last reply.
2. The supervisor ends the worker process and its tmux session. It sends no
   key to the terminal, so no key can land on a wrong screen. The prompt is
   never answered. An external process that the task started can continue.
3. The supervisor starts a new worker. The channel accepts no task until the
   new worker calls `ready`.
4. The task is never run again automatically. The same request ID returns the
   failed task. The new worker is told that every earlier request has ended.
5. `host-status.json` keeps the last ended task as `ended`.

If the worker ends for any other reason during a task, the channel records
that task as `failed` with reason `session_ended` when it starts again.

A new worker forgets the Computer Use approvals of the old worker. The next
task that controls an app shows its prompt again.

### Automatic recovery

A new worker loads the current login from the Mac. Thus the restart after a
`login_expired` task is the recovery. A worker is ready only after Claude Code
answers its first message, so a ready worker has a login that works.

A worker that is not ready gets `needs_local_input` after 60 seconds, with a
reason and an action. For `not_ready`, `login_expired` and
`usage_limit`, the supervisor restarts the worker after 5 minutes. The wait doubles after each
restart, up to 6 hours, and starts again at 5 minutes when a worker is ready.
A prompt does not change after a restart, so the supervisor waits for the
user. If the status stays `login_expired`,
run `./mac/host.sh` on the Mac and enter `/login`. A restart can interrupt that
login if it takes longer than the current wait.

### Limits of this design

- The supervisor never answers a prompt, except the two prompts described in
  "Install and start". Approval belongs to the user.
- Claude Code 2.1.334 asks "Claude wants to use SketchUp" with "SketchUp (full
  access)". The supervisor does not answer this text. A SketchUp task that
  needs Computer Use waits for the user after each worker restart.
- A worker that waits for background work without a reply shows no progress.
  Its task ends after 30 minutes. The worker instructions tell it to reply at
  least every 10 minutes.
- A prompt that shows while no task is active is found only when the next task
  does not start.
- A worker that lost its tmux session has no screen to read. The supervisor
  ends it after 60 minutes without a reply.

## Tests

```sh
python3 -B -m unittest discover -s mac/tests -v
PYTHONPATH=bridge python3 -B -m unittest discover -s bridge/tests
```

Transport tests do not prove native app control or permission readiness.
Verify the live round trip with the status check and Calculator task above.
Keep test work separate from a valuable open model. Run `./mac/install.sh`
after source updates when current Mac work has ended, then start the host.

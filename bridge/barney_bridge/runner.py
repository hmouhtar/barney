"""One Claude Code turn in a project folder through the Agent SDK.

The session behaves like `claude` started in that folder: Claude Code's own
system prompt, user and project settings, CLAUDE.md files, and the user's MCP
servers. The bridge only appends a short Telegram note and adds tools to
send files and schedule later turns.
"""

from __future__ import annotations

import asyncio
import logging
import os
import shutil
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Protocol

from claude_agent_sdk import (
    TERMINAL_TASK_STATUSES,
    AssistantMessage,
    ClaudeAgentOptions,
    ClaudeSDKClient,
    ResultMessage,
    SystemMessage,
    TaskNotificationMessage,
    TaskStartedMessage,
    TaskUpdatedMessage,
    TextBlock,
    ToolUseBlock,
    create_sdk_mcp_server,
    tool,
)

from .schedule import Schedule, parse_time

log = logging.getLogger(__name__)

SendFile = Callable[[Path, str], Awaitable[str]]

# Telegram's bot upload limit.
MAX_UPLOAD = 50 * 1024 * 1024
# Hermes interrupts a turn after 30 minutes without any agent activity. A hung
# CLI would otherwise hold the topic until /stop.
INACTIVITY_SECONDS = 1800
# Background agents and commands live in the Claude Code process, so the
# session stays open until they end. One that shows no progress for this long
# is given up, and the session closes.
BACKGROUND_SILENCE_SECONDS = 2 * 3600
# When a background task ends, Claude Code runs a turn for its notification.
# Wait this long for that turn to start.
NOTIFICATION_GRACE_SECONDS = 60


def telegram_note(topic: str, folder: Path) -> str:
    now = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M")
    return f"""
# Telegram topic

You run in Barney's Telegram bridge. The user writes to you from the "{topic}"
topic of the configured Telegram group, usually on a phone. This session runs
in {folder}.

- When your turn ends, the bridge posts your final message to the topic. Put
  everything the user needs in that final message. Text between tool calls
  appears only as a short progress hint.
- Write for a phone screen. Lead with the answer. Use short paragraphs and
  lists. Telegram shows bold, italics, inline code, code blocks, and links.
  Avoid tables and deep nesting.
- To send a screenshot, image, or any other file, call
  mcp__telegram__send_file with an absolute path. Images appear inline. Do this
  instead of saying that you cannot attach files.
- Files and photos from the user are saved on disk. Their paths appear in the
  message as "[Attached file: <path>]". Read them with the Read tool.
- To check back later, call mcp__telegram__schedule_turn with a time and a
  prompt. At that time the bridge sends the prompt to this topic as a new
  message, and your answer is posted here. Write the prompt so that it makes
  sense on its own days later. Use list_scheduled and cancel_scheduled to
  manage jobs. Do not use CronCreate or other session timers: this session
  ends when your turn and its background tasks end. The current UTC time is
  {now}.
- Background agents and background commands keep running after your turn
  ends. When one finishes, you get its notification in a new turn. The bridge
  posts your final message of that turn to the topic as a new message, so
  write it for the user. While background work runs, a new user message comes
  to this same session. In your final message, say what still runs in the
  background.
- A message that starts with "codex:" goes to the Codex CLI in this folder
  instead of you. You do not see those messages or Codex's answers, only the
  files that Codex changes.
- You cannot show interactive prompts or menus. Ask questions in your final
  message. The user answers in the topic.
- The user can send /stop to interrupt you and /new to start a new
  conversation in this folder. A message that the user sends while you work
  waits until your turn ends. A message that starts with "!" interrupts your
  turn, and you get it next.
"""


@dataclass
class Result:
    text: str = ""
    is_error: bool = False
    errors: list[str] = field(default_factory=list)
    interrupted: bool = False


class Hold(Protocol):
    """How the topic takes part in a session that background tasks keep open."""

    async def reply(self, result: Result) -> None:
        """Post the answer to the user's message now."""

    async def note(self, result: Result) -> None:
        """Post the answer of a background notification turn."""

    async def follow_up(self) -> str | None:
        """Wait for the user's next message. None ends the session."""

    def tasks(self, running: list[str]) -> None:
        """The descriptions of the background tasks that still run."""


_END, _TIMEOUT, _OTHER = object(), object(), object()


class _Stream:
    """Reads SDK messages without cancelling a pending read, so that a read
    can wait together with the user's next message."""

    def __init__(self, messages):
        self.messages = messages.__aiter__()
        self.pending: asyncio.Future | None = None

    async def next(self, timeout: float, other: asyncio.Future | None = None):
        if self.pending is None:
            self.pending = asyncio.ensure_future(self.messages.__anext__())
        waiting = {self.pending} | ({other} if other else set())
        done, _ = await asyncio.wait(waiting, timeout=timeout, return_when=asyncio.FIRST_COMPLETED)
        if self.pending in done:
            future, self.pending = self.pending, None
            try:
                return future.result()
            except StopAsyncIteration:
                return _END
        return _OTHER if other is not None and other in done else _TIMEOUT

    def close(self) -> None:
        if self.pending is not None:
            self.pending.cancel()


class _Answer:
    """The final answer of one turn, collected from the stream."""

    def __init__(self) -> None:
        self.reset()

    def reset(self) -> None:
        self.text = ""
        self.message_id = None
        self.error = None

    def add(self, message: AssistantMessage) -> None:
        text = "\n".join(block.text for block in message.content if isinstance(block, TextBlock)).strip()
        has_tools = any(isinstance(block, ToolUseBlock) for block in message.content)
        self.error = message.error
        if has_tools or message.stop_reason != "end_turn" or self.error:
            self.text = ""
            self.message_id = None
        elif text:
            # A final answer can arrive in several blocks with the same
            # message ID. Empty thinking blocks do not erase text that
            # already arrived.
            if message.message_id and message.message_id == self.message_id:
                self.text += "\n" + text
            else:
                self.text = text
            self.message_id = message.message_id

    def finish(self, message: ResultMessage) -> Result:
        interrupted = getattr(message, "terminal_reason", None) in {"aborted_streaming", "aborted_tools"}
        text = (message.result or "").strip()
        errors = list(message.errors or [])
        is_error = message.is_error
        if not text and not is_error and not interrupted:
            if self.text and not self.error:
                text = self.text
                log.info("Recovered final assistant text (session %s)", message.session_id)
            else:
                is_error = True
                errors.append(
                    f"Claude returned {self.error}." if self.error else
                    "Claude ended this turn without a final reply. Completion is unconfirmed."
                )
        self.reset()
        return Result(text=text, is_error=is_error, errors=errors, interrupted=interrupted)


def _track(tasks: dict[str, dict], message: SystemMessage) -> dict | None:
    """Follow the task events. Returns a background task that just ended."""
    if isinstance(message, TaskStartedMessage):
        tasks[message.task_id] = {
            "description": message.description,
            "background": bool(message.data.get("is_backgrounded")),
        }
    elif isinstance(message, TaskUpdatedMessage) and message.task_id in tasks:
        task, patch = tasks[message.task_id], message.patch or {}
        if "is_backgrounded" in patch:
            task["background"] = bool(patch["is_backgrounded"])
        if patch.get("description"):
            task["description"] = patch["description"]
        if patch.get("status") in TERMINAL_TASK_STATUSES:
            ended = tasks.pop(message.task_id)
            return ended if ended["background"] else None
    elif isinstance(message, TaskNotificationMessage) and message.task_id in tasks:
        ended = tasks.pop(message.task_id)
        return ended if ended["background"] else None
    return None


def _running(tasks: dict[str, dict]) -> list[str]:
    return [task["description"] for task in tasks.values() if task["background"]]


def _text(text: str, error: bool = False) -> dict[str, Any]:
    result: dict[str, Any] = {"content": [{"type": "text", "text": text}]}
    if error:
        result["is_error"] = True
    return result


def _schedule_tools(schedule: Schedule, folder: str) -> list:
    @tool(
        "schedule_turn",
        "Schedule a turn in this Telegram topic. At the given time the bridge "
        "sends the prompt to this topic as a new message in the current "
        "conversation, and the answer is posted to the user. The job runs once.",
        {
            "type": "object",
            "properties": {
                "at": {"type": "string", "description": "ISO 8601 time with a UTC offset, for example 2026-10-22T09:00:00-04:00"},
                "prompt": {"type": "string", "description": "What to do then. It must make sense on its own."},
            },
            "required": ["at", "prompt"],
        },
    )
    async def schedule_turn(args: dict[str, Any]) -> dict[str, Any]:
        try:
            when = parse_time(args["at"])
        except ValueError as exc:
            return _text(str(exc), error=True)
        if when <= datetime.now(timezone.utc):
            return _text("That time is in the past.", error=True)
        if not args.get("prompt", "").strip():
            return _text("Give a prompt.", error=True)
        job = schedule.add(folder, when, args["prompt"].strip())
        return _text(f"Scheduled job {job['id']} for {job['at']} (UTC).")

    @tool("list_scheduled", "List the scheduled turns of this topic.", {"type": "object", "properties": {}})
    async def list_scheduled(args: dict[str, Any]) -> dict[str, Any]:
        jobs = schedule.for_folder(folder)
        if not jobs:
            return _text("No scheduled turns.")
        return _text("\n".join(f"{job['id']}  {job['at']} UTC  {job['prompt'][:200]}" for job in jobs))

    @tool(
        "cancel_scheduled",
        "Cancel a scheduled turn of this topic.",
        {"type": "object", "properties": {"id": {"type": "string"}}, "required": ["id"]},
    )
    async def cancel_scheduled(args: dict[str, Any]) -> dict[str, Any]:
        if schedule.cancel(folder, args["id"].strip()):
            return _text(f"Cancelled {args['id']}.")
        return _text(f"No job {args['id']} in this topic.", error=True)

    return [schedule_turn, list_scheduled, cancel_scheduled]


def upload_problem(path: Path) -> str | None:
    """Why this file cannot go to Telegram, or None if it can."""
    if not path.is_absolute():
        return "Use an absolute path."
    if not path.is_file():
        return f"No file at {path}."
    if not 0 < path.stat().st_size <= MAX_UPLOAD:
        return "The file is empty or larger than 50 MB."
    return None


def _telegram_server(send_file: SendFile, schedule: Schedule, folder: str):
    @tool(
        "send_file",
        "Send a file from this machine to the user's Telegram topic. Images "
        "(png, jpg, jpeg, gif, webp) appear inline as photos. Other files arrive "
        "as documents. The limit is 50 MB.",
        {
            "type": "object",
            "properties": {
                "path": {"type": "string", "description": "Absolute path of the file"},
                "caption": {"type": "string", "description": "Optional short caption"},
            },
            "required": ["path"],
        },
    )
    async def send_file_tool(args: dict[str, Any]) -> dict[str, Any]:
        path = Path(args["path"]).expanduser()
        if problem := upload_problem(path):
            return {"content": [{"type": "text", "text": problem}], "is_error": True}
        try:
            message = await send_file(path, args.get("caption") or "")
        except Exception as exc:  # report Telegram errors to Claude
            return {"content": [{"type": "text", "text": f"Telegram rejected the file: {exc}"}], "is_error": True}
        return {"content": [{"type": "text", "text": message}]}

    return create_sdk_mcp_server("telegram", tools=[send_file_tool, *_schedule_tools(schedule, folder)])


def build_options(topic: str, folder: Path, model: str | None, resume: str | None, send_file: SendFile, schedule: Schedule, stderr: Callable[[str], None], effort: str | None = None) -> ClaudeAgentOptions:
    return ClaudeAgentOptions(
        cwd=str(folder),
        cli_path=os.environ.get("BARNEY_CLAUDE_CLI") or shutil.which("claude"),
        # Set on every turn: a resumed session otherwise keeps the model it last used.
        model=model,
        effort=effort,
        resume=resume,
        permission_mode="bypassPermissions",
        system_prompt={"type": "preset", "preset": "claude_code", "append": telegram_note(topic, folder)},
        mcp_servers={"telegram": _telegram_server(send_file, schedule, topic)},
        # Nobody can answer an interactive question over Telegram.
        disallowed_tools=["AskUserQuestion"],
        # setting_sources stays None: user, project, and local settings all load.
        env={"TELEGRAM_BOT_TOKEN": "", "BARNEY_TELEGRAM_BOT_TOKEN": ""},
        stderr=stderr,
        # Large tool results, such as screenshots, exceed the 1 MB default.
        max_buffer_size=64 * 1024 * 1024,
    )


async def run_turn(
    *,
    topic: str,
    folder: Path,
    prompt: str,
    session_id: str | None,
    model: str | None,
    send_file: SendFile,
    schedule: Schedule,
    on_session: Callable[[str], None],
    on_text: Callable[[str], None],
    on_tool: Callable[[str, dict], None],
    on_client: Callable[[ClaudeSDKClient | None], None],
    hold: Hold | None = None,
    effort: str | None = None,
) -> Result | None:
    """Run the user's turn. Returns its answer, or None when the answers went
    to hold.

    Without background tasks, the session ends with the turn. With them, and
    with a hold, the answer goes to hold.reply and the session stays open:
    notification turns go to hold.note, and the user's next messages run in
    the same session. The session ends when no background task is left.
    """
    stderr_tail: list[str] = []

    def stderr(line: str) -> None:
        stderr_tail[:] = (stderr_tail + [line])[-20:]
        log.debug("claude[%s]: %s", topic, line)

    attempts = [session_id, None] if session_id else [None]
    for resume in attempts:
        started = False
        options = build_options(topic, folder, model, resume, send_file, schedule, stderr, effort)
        try:
            async with ClaudeSDKClient(options) as client:
                on_client(client)
                await client.query(prompt)
                # receive_response stops at the first result, even when it
                # belongs to an injected background-task notification.
                stream = _Stream(client.receive_messages())
                answer = _Answer()
                tasks: dict[str, dict] = {}
                # Background tasks that ended while no turn ran. Their
                # notification turn has not come yet.
                ended: list[dict] = []
                # in_turn: the user's turn runs. busy: a notification turn runs.
                in_turn, busy, replied = True, False, False
                # A notification turn ended while the user's turn ran. Claude
                # Code may have answered the user's message inside it, and then
                # no result for the user's turn follows.
                absorbed = False
                follow: asyncio.Future | None = None

                async def answered(result: Result) -> Result | None:
                    """Give the user's answer to hold, or return it to end the session."""
                    nonlocal in_turn, replied
                    if hold is None or not (replied or _running(tasks)):
                        return result
                    await hold.reply(result)
                    in_turn, replied = False, True
                    return None

                try:
                    while True:
                        running = _running(tasks)
                        if not in_turn and not busy:
                            hold.tasks(running)
                            if follow is None:
                                follow = asyncio.ensure_future(hold.follow_up())
                            # A message that is already taken still runs here.
                            if not running and not ended and not follow.done():
                                return None
                        if in_turn and absorbed:
                            timeout = NOTIFICATION_GRACE_SECONDS
                        elif in_turn or busy:
                            timeout = INACTIVITY_SECONDS
                        else:
                            timeout = BACKGROUND_SILENCE_SECONDS if running else NOTIFICATION_GRACE_SECONDS
                        # A message sent during a notification turn joins that
                        # turn, so it waits until the turn ends.
                        message = await stream.next(timeout, None if in_turn or busy else follow)
                        if message is _TIMEOUT and in_turn and absorbed:
                            log.info("The user's turn in %s was answered inside a notification turn", topic)
                            absorbed = False
                            if (done := await answered(Result())) is not None:
                                return done
                            continue
                        absorbed = False
                        if message is _OTHER:
                            text, follow = follow.result(), None
                            if text is None:
                                log.info("Session in %s ends with %d background tasks", topic, len(running))
                                return None
                            await client.query(text)
                            in_turn = True
                            continue
                        if message is _TIMEOUT:
                            if in_turn or busy:
                                log.error("No activity for %ds in %s, interrupting", INACTIVITY_SECONDS, topic)
                                try:
                                    await asyncio.wait_for(client.interrupt(), 30)
                                except Exception:
                                    pass
                                stuck = Result(is_error=True, errors=[f"No activity for {INACTIVITY_SECONDS // 60} minutes, so the turn was stopped."])
                                if in_turn:
                                    return await answered(stuck)
                                await hold.note(stuck)
                            elif running:
                                log.warning("Background tasks in %s gave no sign for %ds: %s", topic, timeout, running)
                                await hold.note(Result(is_error=True, errors=[
                                    f"No progress from {', '.join(running)} for {timeout // 3600} hours, so the background work was ended."
                                ]))
                            else:
                                await hold.note(Result(text="\n".join(
                                    f"Background task finished ({task['status']}): {task['description']}" for task in ended
                                )))
                            return None
                        if message is _END:
                            if in_turn:
                                return await answered(Result(interrupted=True))
                            if running or busy:
                                await hold.note(Result(is_error=True, errors=["Claude Code exited while background work ran."]))
                            return None

                        if isinstance(message, SystemMessage):
                            if message.subtype == "init":
                                started = True
                                if message.data.get("session_id"):
                                    on_session(message.data["session_id"])
                            elif (task := _track(tasks, message)) is not None and not in_turn:
                                task["status"] = getattr(message, "status", None) or (message.patch or {}).get("status", "ended")
                                ended.append(task)
                        elif isinstance(message, AssistantMessage) and message.parent_tool_use_id is None:
                            busy = busy or not in_turn
                            answer.add(message)
                            for block in message.content:
                                if isinstance(block, TextBlock):
                                    on_text(block.text)
                                elif isinstance(block, ToolUseBlock):
                                    on_tool(block.name, block.input)
                        elif isinstance(message, ResultMessage):
                            origin = getattr(message, "origin", None)
                            if (origin and origin.get("kind") != "human") or not in_turn:
                                result = answer.finish(message)
                                log.info("Background result in %s: origin=%s, error=%s, reply_chars=%d",
                                         topic, (origin or {}).get("kind"), result.is_error, len(result.text))
                                busy = False
                                absorbed = in_turn
                                ended.clear()
                                if hold is not None and replied and (result.text or result.is_error):
                                    await hold.note(result)
                                continue
                            on_session(message.session_id)
                            result = answer.finish(message)
                            log.info(
                                "Turn result in %s: subtype=%s, error=%s, interrupted=%s, reply_chars=%d, terminal_reason=%s",
                                topic, message.subtype, result.is_error, result.interrupted, len(result.text),
                                getattr(message, "terminal_reason", None),
                            )
                            if (done := await answered(result)) is not None:
                                return done
                finally:
                    stream.close()
                    if follow is not None:
                        follow.cancel()
        except Exception:
            if resume and not started:
                log.warning("Resume of %s failed in %s, starting a new session", resume, topic)
                continue
            if stderr_tail:
                log.error("claude stderr (%s):\n%s", topic, "\n".join(stderr_tail))
            raise
        finally:
            on_client(None)
    return Result(is_error=True, errors=["Claude did not start."])
